package com.treble;

import android.os.SystemClock;
import android.view.KeyEvent;
import android.view.MotionEvent;
import java.io.*;
import java.lang.reflect.*;
import java.net.*;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.*;
import java.util.concurrent.*;
import java.util.regex.*;

/**
 * WSATreble guest window bridge.
 *
 * Runs inside Android via app_process.  It enumerates Android tasks, captures
 * the display with the platform screencap path, and streams raw RGBA frames plus
 * task metadata to the native Windows host over a QEMU hostfwd TCP channel.
 * Input / task commands from the host are executed against ActivityTaskManager
 * and InputManager through the platform command-line tools.
 */
public final class WindowBridge {
    static final int DEFAULT_PORT = 5600;

    static final Object SEND_LOCK = new Object();
    static volatile DataOutputStream out;
    static volatile Socket client;
    static volatile long generation = 0;
    static volatile int activeTask = -1;
    static volatile String lastSig = "";
    static volatile int lastSentTask = Integer.MIN_VALUE;
    static volatile int seq = 0;
    static final ExecutorService CMDS = Executors.newSingleThreadExecutor();

    static final Pattern TASK_RE = Pattern.compile("\\* Task\\{.*?#(\\d+)");
    static final Pattern FOCUS_RE = Pattern.compile("mFocusedApp=ActivityRecord\\{.*? t(\\d+)\\}");
    static final Pattern HIST_RE = Pattern.compile("Hist\\s+#0:\\s+ActivityRecord\\{.*?\\s+u\\d+\\s+([^\\s/]+)/([^\\s]+)\\s+t(\\d+)\\}");
    static final Pattern AFF_RE = Pattern.compile("A=\\d+:([^\\s]+)");

    static final class TaskInfo {
        int id;
        String pkg = "";
        String cls = "";
        String label = "";
        boolean visible = true;
    }

    static String runText(String... cmd) {
        try {
            ProcessBuilder pb = new ProcessBuilder(cmd);
            pb.redirectErrorStream(true);
            Process p = pb.start();
            ByteArrayOutputStream bo = new ByteArrayOutputStream();
            byte[] buf = new byte[8192];
            try (InputStream in = p.getInputStream()) {
                int n;
                while ((n = in.read(buf)) > 0) bo.write(buf, 0, n);
            }
            p.waitFor();
            return new String(bo.toByteArray(), StandardCharsets.UTF_8);
        } catch (Exception e) {
            return "";
        }
    }

    static byte[] runBytes(String... cmd) {
        try {
            ProcessBuilder pb = new ProcessBuilder(cmd);
            pb.redirectErrorStream(false);
            Process p = pb.start();
            ByteArrayOutputStream bo = new ByteArrayOutputStream();
            byte[] buf = new byte[16384];
            try (InputStream in = p.getInputStream()) {
                int n;
                while ((n = in.read(buf)) > 0) bo.write(buf, 0, n);
            }
            p.waitFor();
            return bo.toByteArray();
        } catch (Exception e) {
            return null;
        }
    }

    static String prettyLabel(String pkg, String cls) {
        String p = pkg == null ? "" : pkg;
        String l = p.toLowerCase(Locale.ROOT);
        if (l.contains("launcher") || l.contains("trebuchet")) return "主屏幕";
        if (l.contains("settings")) return "设置";
        if (l.contains("chrome")) return "Chrome";
        if (l.contains("browser")) return "浏览器";
        if (l.contains("dialer") || l.contains("contacts")) return "电话";
        if (l.contains("messaging") || l.contains("mms")) return "信息";
        if (l.contains("camera")) return "相机";
        if (l.contains("gallery") || l.contains("photos")) return "相册";
        if (l.contains("clock") || l.contains("deskclock")) return "时钟";
        if (l.contains("calendar")) return "日历";
        if (l.contains("calculater") || l.contains("calculator")) return "计算器";
        if (l.contains("files") || l.contains("documentsui")) return "文件";
        if (l.contains("music") || l.contains("media")) return "音乐";
        if (l.contains("provision")) return "设置向导";
        if (p.isEmpty()) return "Android";
        int dot = p.lastIndexOf('.');
        String base = dot >= 0 ? p.substring(dot + 1) : p;
        if (!base.isEmpty()) return Character.toUpperCase(base.charAt(0)) + base.substring(1);
        return p;
    }

    static volatile String lastTaskError = "";

    static Object getAtm() throws Exception {
        Class<?> c = Class.forName("android.app.ActivityTaskManager");
        return c.getMethod("getService").invoke(null);
    }

    // The AIDL proxy returned by getService() is a package-private class, so
    // Method.invoke on methods reflected from proxy.getClass() fails with
    // IllegalAccessException.  Resolve methods on the public interface type
    // instead; virtual dispatch still reaches the proxy implementation.
    static Method atmMethod(String name, Class<?>... types) throws Exception {
        Class<?> iface = Class.forName("android.app.IActivityTaskManager");
        return iface.getMethod(name, types);
    }

    // Run a system service's native dump() directly over binder, writing into a
    // file descriptor we own.  This produces the same text as `dumpsys <svc>`
    // without spawning a full ART app_process for every poll.
    static String dumpService(String service, String... args) {
        File tmp = new File("/data/local/tmp/.tbdump_" + service);
        try (RandomAccessFile raf = new RandomAccessFile(tmp, "rw")) {
            raf.setLength(0);
            Class<?> sm = Class.forName("android.os.ServiceManager");
            Object binder = sm.getMethod("getService", String.class).invoke(null, service);
            if (binder == null) return "";
            Class<?> ib = Class.forName("android.os.IBinder");
            Method dump = ib.getMethod("dump", java.io.FileDescriptor.class, String[].class);
            dump.invoke(binder, raf.getFD(), args);
            raf.seek(0);
            byte[] buf = new byte[8192];
            ByteArrayOutputStream bo = new ByteArrayOutputStream();
            int n;
            while ((n = raf.read(buf)) > 0) bo.write(buf, 0, n);
            return new String(bo.toByteArray(), StandardCharsets.UTF_8);
        } catch (Throwable t) {
            lastTaskError = "dump " + service + ": " + t;
            return "";
        }
    }

    static Object field(Object o, String n) {
        Class<?> c = o.getClass();
        while (c != null) {
            try {
                Field f = c.getDeclaredField(n);
                f.setAccessible(true);
                return f.get(o);
            } catch (Throwable ignored) {
                c = c.getSuperclass();
            }
        }
        return null;
    }

    static List<TaskInfo> getTasksBinder() {
        ArrayList<TaskInfo> raw = new ArrayList<>();
        int focusedId = -1;
        try {
            Object atm = getAtm();
            Method gt = atmMethod("getTasks", int.class, boolean.class, boolean.class);
            Object r = gt.invoke(atm, 64, false, false);
            if (!(r instanceof List)) {
                lastTaskError = "getTasks returned " + (r == null ? "null" : r.getClass().getName());
                return null;
            }
            lastTaskError = "";
            for (Object t : (List<?>) r) {
                Object disp = field(t, "displayId");
                if (disp instanceof Number && ((Number) disp).intValue() != 0) continue;
                Object ido = field(t, "taskId");
                if (!(ido instanceof Number)) continue;
                TaskInfo ti = new TaskInfo();
                ti.id = ((Number) ido).intValue();
                Object vis = field(t, "isVisible");
                ti.visible = vis == null || Boolean.TRUE.equals(vis);
                Object foc = field(t, "isFocused");
                if (Boolean.TRUE.equals(foc) && focusedId < 0) focusedId = ti.id;
                Object comp = field(t, "topActivity");
                if (comp == null) comp = field(t, "baseActivity");
                if (comp == null) comp = field(t, "realActivity");
                if (comp != null) {
                    try {
                        ti.pkg = String.valueOf(comp.getClass().getMethod("getPackageName").invoke(comp));
                        ti.cls = String.valueOf(comp.getClass().getMethod("getClassName").invoke(comp));
                    } catch (Throwable ignored) {}
                }
                if (ti.pkg == null || ti.pkg.isEmpty() || ti.pkg.equals("null")) {
                    Object lab = field(t, "label");
                    if (lab instanceof CharSequence) ti.pkg = lab.toString();
                }
                if (ti.pkg == null || ti.pkg.isEmpty() || ti.pkg.equals("null")) continue;
                ti.label = prettyLabel(ti.pkg, ti.cls);
                raw.add(ti);
            }
        } catch (Throwable e) {
            lastTaskError = "tasks: " + e;
            return null;
        }
        if (raw.isEmpty()) return raw;
        ArrayList<TaskInfo> out = new ArrayList<>();
        if (focusedId > 0) {
            for (TaskInfo t : raw) if (t.id == focusedId) { out.add(t); break; }
        }
        for (TaskInfo t : raw) if (t.id != focusedId) out.add(t);
        return out;
    }

    static List<TaskInfo> parseTasks(String dump) {
        LinkedHashMap<Integer, TaskInfo> map = new LinkedHashMap<>();
        int focused = -1;
        Matcher fm = FOCUS_RE.matcher(dump);
        if (fm.find()) {
            try { focused = Integer.parseInt(fm.group(1)); } catch (Exception ignored) {}
        }
        TaskInfo cur = null;
        boolean haveHist = false;
        for (String line : dump.split("\n")) {
            Matcher tm = TASK_RE.matcher(line);
            if (tm.find()) {
                cur = new TaskInfo();
                try { cur.id = Integer.parseInt(tm.group(1)); } catch (Exception e) { cur = null; continue; }
                cur.visible = !line.contains("visible=false");
                Matcher am = AFF_RE.matcher(line);
                if (am.find()) {
                    String a = am.group(1);
                    // affinity usually "10123:pkg"
                    int c = a.indexOf(':');
                    cur.pkg = c >= 0 ? a.substring(c + 1) : a;
                }
                map.put(cur.id, cur);
                haveHist = false;
                continue;
            }
            if (cur == null) continue;
            Matcher hm = HIST_RE.matcher(line);
            if (hm.find() && !haveHist) {
                cur.pkg = hm.group(1);
                cur.cls = hm.group(2);
                cur.label = prettyLabel(cur.pkg, cur.cls);
                haveHist = true;
            }
        }
        // stable ordering: focused first, then by textual dump order
        ArrayList<TaskInfo> out = new ArrayList<>();
        if (focused >= 0 && map.containsKey(focused)) out.add(map.remove(focused));
        for (TaskInfo t : map.values()) {
            if (t.pkg == null || t.pkg.isEmpty()) continue;
            if (t.label.isEmpty()) t.label = prettyLabel(t.pkg, t.cls);
            out.add(t);
        }
        return out;
    }

    static String jsonEscape(String s) {
        if (s == null) return "";
        StringBuilder b = new StringBuilder();
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            switch (c) {
                case '"': b.append("\\\""); break;
                case '\\': b.append("\\\\"); break;
                case '\n': b.append("\\n"); break;
                case '\r': b.append("\\r"); break;
                case '\t': b.append("\\t"); break;
                default:
                    if (c < 0x20) b.append(String.format("\\u%04x", (int) c));
                    else b.append(c);
            }
        }
        return b.toString();
    }

    static void sendControl(DataOutputStream o, String json) throws IOException {
        byte[] payload = json.getBytes(StandardCharsets.UTF_8);
        synchronized (SEND_LOCK) {
            o.writeInt(1 + payload.length);
            o.writeByte('J');
            o.write(payload);
            o.flush();
        }
    }

    static void sendFrame(DataOutputStream o, int taskId, byte[] png) throws IOException {
        synchronized (SEND_LOCK) {
            o.writeInt(1 + 12 + png.length);
            o.writeByte('I');
            o.writeInt(taskId);
            o.writeInt(seq++);
            o.writeInt(png.length);
            o.write(png);
            o.flush();
        }
    }

    static int le32(byte[] b, int off) {
        return (b[off] & 0xff) | ((b[off + 1] & 0xff) << 8)
                | ((b[off + 2] & 0xff) << 16) | ((b[off + 3] & 0xff) << 24);
    }

    static void sendRawFrame(DataOutputStream o, int taskId, int w, int h,
                             byte[] data, int off, int pixLen) throws IOException {
        synchronized (SEND_LOCK) {
            o.writeInt(21 + pixLen);
            o.writeByte('R');
            o.writeInt(taskId);
            o.writeInt(seq++);
            o.writeInt(w);
            o.writeInt(h);
            o.writeInt(pixLen);
            o.write(data, off, pixLen);
            o.flush();
        }
    }

    static String sig(byte[] png) throws Exception {
        MessageDigest md = MessageDigest.getInstance("SHA-1");
        byte[] d = md.digest(png);
        StringBuilder b = new StringBuilder();
        for (byte x : d) b.append(String.format("%02x", x & 0xff));
        return b.toString();
    }

    static String optString(String json, String key, String def) {
        Matcher m = Pattern.compile("\"" + Pattern.quote(key) + "\"\\s*:\\s*\"((?:\\\\.|[^\"\\\\])*)\"").matcher(json);
        if (!m.find()) return def;
        String s = m.group(1);
        StringBuilder b = new StringBuilder();
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            if (c == '\\' && i + 1 < s.length()) {
                char n = s.charAt(++i);
                if (n == 'n') b.append('\n');
                else if (n == 'r') b.append('\r');
                else if (n == 't') b.append('\t');
                else b.append(n);
            } else b.append(c);
        }
        return b.toString();
    }

    static int optInt(String json, String key, int def) {
        Matcher m = Pattern.compile("\"" + Pattern.quote(key) + "\"\\s*:\\s*(-?\\d+)").matcher(json);
        if (!m.find()) return def;
        try { return Integer.parseInt(m.group(1)); } catch (Exception e) { return def; }
    }

    static Object imInstance = null;
    static Method imInject = null;
    static boolean imInit = false;

    static synchronized boolean injectInput(android.view.InputEvent ev) {
        try {
            if (!imInit) {
                imInit = true;
                Class<?> c = Class.forName("android.hardware.input.InputManager");
                imInstance = c.getMethod("getInstance").invoke(null);
                imInject = c.getMethod("injectInputEvent", android.view.InputEvent.class, int.class);
            }
            if (imInstance == null || imInject == null) return false;
            Object r = imInject.invoke(imInstance, ev, 0);
            return Boolean.TRUE.equals(r);
        } catch (Throwable t) {
            return false;
        }
    }

    static final int TOUCH_SOURCE = 4098; // InputDevice.SOURCE_TOUCHSCREEN

    static boolean injectMotion(MotionEvent e) {
        try { e.setSource(TOUCH_SOURCE); } catch (Throwable ignored) {}
        return injectInput(e);
    }

    static boolean injectTap(int x, int y) {
        try {
            long t = SystemClock.uptimeMillis();
            MotionEvent d = MotionEvent.obtain(t, t, MotionEvent.ACTION_DOWN, x, y, 0);
            boolean ok = injectMotion(d);
            d.recycle();
            MotionEvent u = MotionEvent.obtain(t, t + 16, MotionEvent.ACTION_UP, x, y, 0);
            ok = injectMotion(u) && ok;
            u.recycle();
            return ok;
        } catch (Throwable t) {
            return false;
        }
    }

    static boolean injectSwipe(int x1, int y1, int x2, int y2, int ms) {
        try {
            int dur = Math.max(60, Math.min(3000, ms));
            int steps = Math.max(4, Math.min(16, dur / 25));
            long t = SystemClock.uptimeMillis();
            MotionEvent d = MotionEvent.obtain(t, t, MotionEvent.ACTION_DOWN, x1, y1, 0);
            boolean ok = injectMotion(d);
            d.recycle();
            for (int i = 1; i <= steps; i++) {
                float f = (float) i / steps;
                float x = x1 + (x2 - x1) * f;
                float y = y1 + (y2 - y1) * f;
                long et = t + (long) dur * i / steps;
                MotionEvent m = MotionEvent.obtain(t, et, MotionEvent.ACTION_MOVE, x, y, 0);
                injectMotion(m);
                m.recycle();
                Thread.sleep(Math.max(8, dur / steps));
            }
            MotionEvent u = MotionEvent.obtain(t, t + dur + 10, MotionEvent.ACTION_UP, x2, y2, 0);
            ok = injectMotion(u) && ok;
            u.recycle();
            return ok;
        } catch (Throwable t) {
            return false;
        }
    }

    static boolean injectKey(int code) {
        try {
            long t = SystemClock.uptimeMillis();
            KeyEvent d = new KeyEvent(t, t, KeyEvent.ACTION_DOWN, code, 0);
            boolean ok = injectInput(d);
            KeyEvent u = new KeyEvent(t, t + 10, KeyEvent.ACTION_UP, code, 0);
            ok = injectInput(u) && ok;
            return ok;
        } catch (Throwable t) {
            return false;
        }
    }

    static long touchDownAt = 0;

    static boolean injectTouch(int action, float x, float y) {
        try {
            long now = SystemClock.uptimeMillis();
            if (action == MotionEvent.ACTION_DOWN || touchDownAt == 0) touchDownAt = now;
            MotionEvent e = MotionEvent.obtain(touchDownAt, now, action, x, y, 0);
            boolean ok = injectMotion(e);
            e.recycle();
            return ok;
        } catch (Throwable t) {
            return false;
        }
    }

    static boolean injectKeyMeta(int code, int meta) {
        try {
            long t = SystemClock.uptimeMillis();
            KeyEvent d = new KeyEvent(t, t, KeyEvent.ACTION_DOWN, code, 0, meta);
            boolean ok = injectInput(d);
            KeyEvent u = new KeyEvent(t, t + 10, KeyEvent.ACTION_UP, code, 0, meta);
            ok = injectInput(u) && ok;
            return ok;
        } catch (Throwable t) {
            return false;
        }
    }

    // Clipboard access through the binder interface. app_process runs under
    // the shell uid, whose package name for clipboard AppOps is com.android.shell.
    static Object cbProxy = null;
    static Method cbGet = null;
    static Method cbSet = null;
    static Class<?> cbDataClass = null;
    static boolean cbInit = false;

    static synchronized void initClipboard() {
        if (cbInit) return;
        cbInit = true;
        try {
            Class<?> sm = Class.forName("android.os.ServiceManager");
            Object binder = sm.getMethod("getService", String.class).invoke(null, "clipboard");
            if (binder == null) return;
            Class<?> ib = Class.forName("android.os.IBinder");
            cbProxy = Class.forName("android.content.IClipboard$Stub")
                    .getMethod("asInterface", ib).invoke(null, binder);
            cbDataClass = Class.forName("android.content.ClipData");
            Class<?> iclip = Class.forName("android.content.IClipboard");
            cbGet = iclip.getMethod("getPrimaryClip", String.class, int.class);
            cbSet = iclip.getMethod("setPrimaryClip", cbDataClass, String.class, int.class);
        } catch (Throwable t) {
            lastTaskError = "clipboard: " + t;
            cbProxy = null;
        }
    }

    static String getGuestClipboard() {
        initClipboard();
        if (cbProxy == null || cbGet == null) return "";
        try {
            Object r = cbGet.invoke(cbProxy, "com.android.shell", 0);
            if (r == null) return "";
            int n = ((Number) r.getClass().getMethod("getItemCount").invoke(r)).intValue();
            StringBuilder sb = new StringBuilder();
            for (int i = 0; i < n; i++) {
                Object item = r.getClass().getMethod("getItemAt", int.class).invoke(r, i);
                Object t = item.getClass().getMethod("getText").invoke(item);
                if (t != null) {
                    if (sb.length() > 0) sb.append('\n');
                    sb.append(t.toString());
                }
            }
            return sb.toString();
        } catch (Throwable t) {
            return "";
        }
    }

    static boolean setGuestClipboard(String text) {
        initClipboard();
        if (cbProxy == null || cbSet == null || cbDataClass == null) return false;
        try {
            Object data = cbDataClass.getMethod("newPlainText", CharSequence.class, CharSequence.class)
                    .invoke(null, "WSATreble", text);
            cbSet.invoke(cbProxy, data, "com.android.shell", 0);
            return true;
        } catch (Throwable t) {
            return false;
        }
    }

    static void doPaste(String text) {
        if (text == null || text.isEmpty()) return;
        boolean clipOk = setGuestClipboard(text);
        if (clipOk) {
            // KEYCODE_V with META_CTRL_ON (0x1000) is handled by TextView,
            // WebView/Chrome and standard Android text editors.
            if (injectKeyMeta(50, 0x1000)) return;
            if (injectKey(279)) return; // KEYCODE_PASTE
        }
        if (!injectText(text)) runInput("text", text.replace(" ", "%s"));
    }

    static final Set<String> seenNotifs = new HashSet<>();
    static boolean notifInitDone = false;
    static long lastNotifPoll = 0;
    static long lastClipPoll = 0;
    static String lastGuestClip = "";

    static String extractExtra(String dump, String key) {
        if (dump == null) return "";
        int idx = dump.indexOf(key + "=");
        if (idx < 0) return "";
        int eol = dump.indexOf('\n', idx);
        if (eol < 0) eol = dump.length();
        String line = dump.substring(idx, eol).trim();
        int p = line.indexOf('(');
        if (p >= 0) {
            line = line.substring(p + 1).trim();
            if (line.endsWith(")")) line = line.substring(0, line.length() - 1);
        } else {
            int eq = line.indexOf('=');
            if (eq >= 0) line = line.substring(eq + 1).trim();
        }
        if (line.equals("null")) return "";
        return line;
    }

    static volatile boolean notifBusy = false;

    static String extraValue(String line) {
        if (line == null) return "";
        int eq = line.indexOf('=');
        if (eq < 0) return "";
        String v = line.substring(eq + 1).trim();
        if (v.equals("null")) return "";
        int p = v.indexOf('(');
        if (p >= 0) {
            int last = v.lastIndexOf(')');
            if (last > p) v = v.substring(p + 1, last);
            else v = v.substring(p + 1);
        }
        return v.trim();
    }

    // Parse `dumpsys notification --noredact` (native dumpsys, much lighter
    // than spawning the `cmd` ART process every poll under TCG).
    static void pollNotifications(DataOutputStream o, long myGen) {
        String dump = dumpService("notification", "--noredact");
        LinkedHashSet<String> cur = new LinkedHashSet<>();
        ArrayList<String[]> found = new ArrayList<>();
        if (dump != null && !dump.isEmpty()) {
            boolean inList = false;
            String pkg = "";
            String key = "";
            String title = "";
            String text = "";
            String big = "";
            boolean inRecord = false;
            for (String ln : dump.split("\n")) {
                if (ln.startsWith("  Notification List:")) { inList = true; continue; }
                if (!inList) continue;
                if (ln.startsWith("  ") && !ln.startsWith("    ") && !ln.trim().isEmpty()) break;
                if (ln.startsWith("    NotificationRecord(")) {
                    if (inRecord && !key.isEmpty() && !pkg.equals("android")) {
                        cur.add(key);
                        String self = text.isEmpty() ? big : text;
                        found.add(new String[]{key, pkg, title, self});
                    }
                    inRecord = true;
                    pkg = "";
                    key = "";
                    title = "";
                    text = "";
                    big = "";
                    int pi = ln.indexOf(" pkg=");
                    if (pi >= 0) {
                        int pe = ln.indexOf(' ', pi + 5);
                        if (pe > pi) pkg = ln.substring(pi + 5, pe).trim();
                    }
                    int ki = ln.indexOf(" key=");
                    if (ki >= 0) {
                        int ke = ln.indexOf(':', ki + 5);
                        if (ke > ki) key = ln.substring(ki + 5, ke).trim();
                    }
                    continue;
                }
                if (!inRecord) continue;
                String t = ln.trim();
                if (t.startsWith("key=") && key.isEmpty()) {
                    key = t.substring(4).trim();
                } else if (t.startsWith("android.title=") && title.isEmpty()) {
                    title = extraValue(t);
                } else if (t.startsWith("android.text=") && text.isEmpty()) {
                    text = extraValue(t);
                } else if (t.startsWith("android.bigText=") && big.isEmpty()) {
                    big = extraValue(t);
                }
            }
            if (inRecord && !key.isEmpty() && !pkg.equals("android")) {
                cur.add(key);
                String self = text.isEmpty() ? big : text;
                found.add(new String[]{key, pkg, title, self});
            }
        }
        if (!notifInitDone) {
            notifInitDone = true;
            seenNotifs.addAll(cur);
            return;
        }
        StringBuilder items = new StringBuilder();
        for (String[] f : found) {
            if (seenNotifs.contains(f[0])) continue;
            seenNotifs.add(f[0]);
            String title = f[2];
            String text = f[3];
            if (title.isEmpty()) title = f[1];
            if (items.length() > 0) items.append(',');
            items.append("{\"key\":\"").append(jsonEscape(f[0]))
                 .append("\",\"pkg\":\"").append(jsonEscape(f[1]))
                 .append("\",\"title\":\"").append(jsonEscape(title))
                 .append("\",\"text\":\"").append(jsonEscape(text)).append("\"}");
        }
        seenNotifs.retainAll(cur);
        if (items.length() > 0 && myGen == generation) {
            try {
                sendControl(o, "{\"type\":\"notifications\",\"items\":[" + items + "]}");
            } catch (Throwable ignored) {}
        }
    }

    static int[] keyForChar(char c) {
        // returns {keyCode, metaState} or null
        if (c >= 'a' && c <= 'z') return new int[]{KeyEvent.KEYCODE_A + (c - 'a'), 0};
        if (c >= 'A' && c <= 'Z') return new int[]{KeyEvent.KEYCODE_A + (c - 'A'), KeyEvent.META_SHIFT_ON};
        if (c >= '0' && c <= '9') return new int[]{KeyEvent.KEYCODE_0 + (c - '0'), 0};
        switch (c) {
            case ' ': return new int[]{KeyEvent.KEYCODE_SPACE, 0};
            case '-': return new int[]{KeyEvent.KEYCODE_MINUS, 0};
            case '_': return new int[]{KeyEvent.KEYCODE_MINUS, KeyEvent.META_SHIFT_ON};
            case '=': return new int[]{KeyEvent.KEYCODE_EQUALS, 0};
            case '+': return new int[]{KeyEvent.KEYCODE_PLUS, 0};
            case '[': return new int[]{KeyEvent.KEYCODE_LEFT_BRACKET, 0};
            case ']': return new int[]{KeyEvent.KEYCODE_RIGHT_BRACKET, 0};
            case '\\': return new int[]{KeyEvent.KEYCODE_BACKSLASH, 0};
            case ';': return new int[]{KeyEvent.KEYCODE_SEMICOLON, 0};
            case ':': return new int[]{KeyEvent.KEYCODE_SEMICOLON, KeyEvent.META_SHIFT_ON};
            case '\'': return new int[]{KeyEvent.KEYCODE_APOSTROPHE, 0};
            case '/': return new int[]{KeyEvent.KEYCODE_SLASH, 0};
            case '?': return new int[]{KeyEvent.KEYCODE_SLASH, KeyEvent.META_SHIFT_ON};
            case '@': return new int[]{KeyEvent.KEYCODE_AT, 0};
            case ',': return new int[]{KeyEvent.KEYCODE_COMMA, 0};
            case '.': return new int[]{KeyEvent.KEYCODE_PERIOD, 0};
            case '!': return new int[]{KeyEvent.KEYCODE_1, KeyEvent.META_SHIFT_ON};
            case '#': return new int[]{KeyEvent.KEYCODE_POUND, 0};
            case '$': return new int[]{KeyEvent.KEYCODE_4, KeyEvent.META_SHIFT_ON};
            case '%': return new int[]{KeyEvent.KEYCODE_5, KeyEvent.META_SHIFT_ON};
            case '&': return new int[]{KeyEvent.KEYCODE_7, KeyEvent.META_SHIFT_ON};
            case '*': return new int[]{KeyEvent.KEYCODE_STAR, 0};
            case '(': return new int[]{KeyEvent.KEYCODE_9, KeyEvent.META_SHIFT_ON};
            case ')': return new int[]{KeyEvent.KEYCODE_0, KeyEvent.META_SHIFT_ON};
            default: return null;
        }
    }

    static boolean injectText(String text) {
        if (text == null || text.isEmpty()) return true;
        try {
            long base = SystemClock.uptimeMillis();
            for (int i = 0; i < text.length(); i++) {
                char c = text.charAt(i);
                if (c == '\n') {
                    if (!injectKey(KeyEvent.KEYCODE_ENTER)) return false;
                    continue;
                }
                int[] km = keyForChar(c);
                if (km == null) return false;
                long t = base + i * 30L;
                KeyEvent d = new KeyEvent(t, t, KeyEvent.ACTION_DOWN, km[0], 0, km[1]);
                injectInput(d);
                KeyEvent u = new KeyEvent(t, t + 10, KeyEvent.ACTION_UP, km[0], 0, km[1]);
                injectInput(u);
                Thread.sleep(8);
            }
            return true;
        } catch (Throwable t) {
            return false;
        }
    }

    static void runInput(String... args) {
        ArrayList<String> cmd = new ArrayList<>();
        cmd.add("/system/bin/input");
        cmd.addAll(Arrays.asList(args));
        try {
            Process p = new ProcessBuilder(cmd).redirectErrorStream(true).start();
            p.waitFor();
        } catch (Exception ignored) {}
    }

    // Display size / density overrides through binder.  Spawning /system/bin/wm
    // starts a fresh ART app_process for every resize, which under TCG blocks
    // for many seconds and steals CPU; calling IWindowManager directly is
    // effectively instant.  Resolve methods on the public hidden interface so
    // Method.invoke on the package-private proxy implementation works.
    static Object wmProxy = null;
    static Method wmSetSize = null;
    static Method wmSetDensity2 = null;
    static Method wmSetDensity3 = null;
    static boolean wmInit = false;

    static synchronized void initWindowManager() {
        if (wmInit) return;
        wmInit = true;
        try {
            Class<?> sm = Class.forName("android.os.ServiceManager");
            Object binder = sm.getMethod("getService", String.class).invoke(null, "window");
            if (binder == null) return;
            Class<?> ib = Class.forName("android.os.IBinder");
            wmProxy = Class.forName("android.view.IWindowManager$Stub")
                    .getMethod("asInterface", ib).invoke(null, binder);
            Class<?> iwm = Class.forName("android.view.IWindowManager");
            for (Method m : iwm.getMethods()) {
                String n = m.getName();
                Class<?>[] pt = m.getParameterTypes();
                if (n.equals("setForcedDisplaySize") && pt.length == 3
                        && pt[0] == int.class && pt[1] == int.class && pt[2] == int.class) {
                    wmSetSize = m;
                } else if (n.equals("setForcedDisplayDensityForUser") && pt.length == 3
                        && pt[0] == int.class && pt[1] == int.class && pt[2] == int.class) {
                    wmSetDensity3 = m;
                } else if (n.equals("setForcedDisplayDensity") && pt.length == 2
                        && pt[0] == int.class && pt[1] == int.class) {
                    wmSetDensity2 = m;
                }
            }
        } catch (Throwable t) {
            lastTaskError = "windowmanager: " + t;
            wmProxy = null;
        }
    }

    static boolean applyDisplayOverride(int w, int h, int density) {
        initWindowManager();
        boolean sizeOk = false;
        boolean densOk = density <= 0;
        if (wmProxy != null) {
            if (wmSetSize != null) {
                try {
                    wmSetSize.invoke(wmProxy, 0, w, h);
                    sizeOk = true;
                } catch (Throwable t) {
                    lastTaskError = "setForcedDisplaySize: " + t;
                }
            }
            if (density > 0) {
                try {
                    if (wmSetDensity3 != null) {
                        wmSetDensity3.invoke(wmProxy, 0, density, 0);
                        densOk = true;
                    } else if (wmSetDensity2 != null) {
                        wmSetDensity2.invoke(wmProxy, 0, density);
                        densOk = true;
                    }
                } catch (Throwable t) {
                    lastTaskError = "setForcedDisplayDensity: " + t;
                }
            }
        }
        if (!sizeOk) {
            runText("/system/bin/wm", "size", w + "x" + h);
        }
        if (!densOk) {
            runText("/system/bin/wm", "density", String.valueOf(density));
        }
        return sizeOk && densOk;
    }

    static void handleCommand(String json) {
        String cmd = optString(json, "cmd", "");
        System.out.println("cmd " + json);
        System.out.flush();
        if (cmd.equals("tap")) {
            int x = optInt(json, "x", 0), y = optInt(json, "y", 0);
            if (!injectTap(x, y)) runInput("tap", String.valueOf(x), String.valueOf(y));
        } else if (cmd.equals("swipe")) {
            int x1 = optInt(json, "x1", 0), y1 = optInt(json, "y1", 0);
            int x2 = optInt(json, "x2", 0), y2 = optInt(json, "y2", 0);
            int ms = Math.max(80, optInt(json, "ms", 250));
            if (!injectSwipe(x1, y1, x2, y2, ms)) {
                runInput("swipe", String.valueOf(x1), String.valueOf(y1),
                        String.valueOf(x2), String.valueOf(y2), String.valueOf(ms));
            }
        } else if (cmd.equals("key")) {
            int code = optInt(json, "code", -1);
            if (code < 0) {
                String k = optString(json, "key", "");
                if (k.equals("back")) code = 4;
                else if (k.equals("home")) code = 3;
                else if (k.equals("recents")) code = 187;
                else if (k.equals("power")) code = 26;
                else if (k.equals("enter")) code = 66;
                else if (k.equals("vol_up")) code = 24;
                else if (k.equals("vol_down")) code = 25;
                else if (k.equals("del")) code = 67;
                else if (k.equals("tab")) code = 61;
                else code = 4;
            }
            if (!injectKey(code)) runInput("keyevent", String.valueOf(code));
        } else if (cmd.equals("text")) {
            String t = optString(json, "text", "");
            if (!t.isEmpty()) {
                if (!injectText(t)) runInput("text", t.replace(" ", "%s"));
            }
        } else if (cmd.equals("focus")) {
            int tid = optInt(json, "task", -1);
            if (tid > 0) {
                try {
                    Object atm = getAtm();
                    atmMethod("setFocusedTask", int.class).invoke(atm, tid);
                } catch (Throwable e) {
                    runText("/system/bin/am", "task", "move-to-front", String.valueOf(tid));
                }
            }
        } else if (cmd.equals("remove")) {
            int tid = optInt(json, "task", -1);
            String pkg = optString(json, "pkg", "");
            if (tid > 0) {
                boolean invoked = false;
                try {
                    Object atm = getAtm();
                    Object r = atmMethod("removeTask", int.class).invoke(atm, tid);
                    invoked = !(r instanceof Boolean) || Boolean.TRUE.equals(r);
                } catch (Throwable e) {
                    invoked = false;
                }
                if (!invoked || (!pkg.isEmpty() && !pkg.equals("com.android.launcher3"))) {
                    try { Thread.sleep(300); } catch (Throwable ignored) {}
                    boolean still = false;
                    List<TaskInfo> bt = getTasksBinder();
                    if (bt != null) {
                        for (TaskInfo t : bt) {
                            if (t.id == tid) { still = true; break; }
                        }
                    }
                    if ((!invoked || still) && !pkg.isEmpty()
                            && !pkg.equals("com.android.launcher3")
                            && !pkg.equals("com.android.settings")) {
                        runText("/system/bin/am", "force-stop", pkg);
                    }
                }
            }
        } else if (cmd.equals("display")) {
            int dw = optInt(json, "w", 0);
            int dh = optInt(json, "h", 0);
            int dens = optInt(json, "density", 0);
            if (dw >= 200 && dh >= 200) {
                boolean ok = applyDisplayOverride(dw, dh, dens);
                System.out.println("display " + dw + "x" + dh + "@" + dens
                        + " ok=" + ok + " err=" + lastTaskError);
                System.out.flush();
            }
        } else if (cmd.equals("touch")) {
            int act = optInt(json, "action", 0);
            int x = optInt(json, "x", 0), y = optInt(json, "y", 0);
            if (!injectTouch(act, x, y)) {
                if (act == 1) runInput("tap", String.valueOf(x), String.valueOf(y));
            }
        } else if (cmd.equals("hotkey")) {
            int code = optInt(json, "code", -1);
            int meta = optInt(json, "meta", 0);
            if (code > 0) injectKeyMeta(code, meta);
        } else if (cmd.equals("paste")) {
            String t = optString(json, "text", "");
            if (!t.isEmpty()) doPaste(t);
        } else if (cmd.equals("clipboard_set")) {
            String t = optString(json, "text", "");
            if (!t.isEmpty()) setGuestClipboard(t);
        } else if (cmd.equals("home")) {
            if (!injectKey(3)) runInput("keyevent", "3");
        }
    }

    static void readCommands(Socket s) {
        try {
            DataInputStream in = new DataInputStream(new BufferedInputStream(s.getInputStream()));
            while (true) {
                int len;
                try { len = in.readInt(); } catch (EOFException eof) { break; }
                if (len <= 0 || len > 1 << 20) break;
                byte[] b = new byte[len];
                in.readFully(b);
                final String json = new String(b, StandardCharsets.UTF_8);
                CMDS.submit(() -> {
                    try { handleCommand(json); } catch (Throwable ignored) {}
                });
            }
        } catch (Throwable ignored) {
        }
    }

    static volatile boolean sendFrames = false;

    static void serve(Socket s, final long gen) throws Exception {
        s.setTcpNoDelay(true);
        DataOutputStream o = new DataOutputStream(new BufferedOutputStream(s.getOutputStream(), 256 * 1024));
        Thread rt = new Thread(() -> readCommands(s), "bridge-cmd");
        rt.setDaemon(true);
        rt.start();
        long lastTasks = 0;
        List<TaskInfo> tasks = new ArrayList<>();
        String lastMeta = "";
        String mySig = "";
        int myLastTask = Integer.MIN_VALUE;
        while (gen == generation) {
            long now = System.currentTimeMillis();
            if (now - lastTasks > 800 || tasks.isEmpty()) {
                lastTasks = now;
                List<TaskInfo> bt = getTasksBinder();
                if (bt != null) {
                    tasks = bt;
                } else {
                    String dump = dumpService("activity", "activities");
                    if (!dump.isEmpty()) tasks = parseTasks(dump);
                }
            }
            int active = tasks.isEmpty() ? -1 : tasks.get(0).id;
            activeTask = active;
            StringBuilder jb = new StringBuilder();
            jb.append("{\"type\":\"tasks\",\"active\":").append(active).append(",\"tasks\":[");
            for (int i = 0; i < tasks.size(); i++) {
                TaskInfo t = tasks.get(i);
                if (i > 0) jb.append(',');
                jb.append("{\"id\":").append(t.id)
                  .append(",\"pkg\":\"").append(jsonEscape(t.pkg))
                  .append("\",\"cls\":\"").append(jsonEscape(t.cls))
                  .append("\",\"label\":\"").append(jsonEscape(t.label))
                  .append("\",\"visible\":").append(t.visible).append('}');
            }
            jb.append("]}");
            String meta = jb.toString();
            if (!meta.equals(lastMeta)) {
                sendControl(o, meta);
                lastMeta = meta;
            }
            if (now - lastNotifPoll >= 4000 && !notifBusy) {
                lastNotifPoll = now;
                notifBusy = true;
                final DataOutputStream no = o;
                final long ng = gen;
                Thread nt = new Thread(() -> {
                    try { pollNotifications(no, ng); } catch (Throwable ignored) {}
                    finally { notifBusy = false; }
                }, "bridge-notif");
                nt.setDaemon(true);
                nt.start();
            }
            if (now - lastClipPoll > 1500) {
                lastClipPoll = now;
                String clip = getGuestClipboard();
                if (!clip.isEmpty() && !clip.equals(lastGuestClip)) {
                    lastGuestClip = clip;
                    try {
                        sendControl(o, "{\"type\":\"clipboard\",\"text\":\"" + jsonEscape(clip) + "\"}");
                    } catch (Throwable ignored) {}
                }
            }
            if (sendFrames && active > 0 && gen == generation) {
                byte[] raw = runBytes("/system/bin/screencap");
                if (raw != null && raw.length >= 16) {
                    int rw = le32(raw, 0);
                    int rh = le32(raw, 4);
                    int fmt = le32(raw, 8);
                    long need = 16L + (long)rw * (long)rh * 4L;
                    if (rw > 0 && rh > 0 && rw <= 4096 && rh <= 4096 && fmt == 1
                            && raw.length >= need) {
                        sendRawFrame(o, active, rw, rh, raw, 16, (int)(need - 16));
                    }
                }
            }
            for (int i = 0; i < 3; i++) {
                if (gen != generation) break;
                Thread.sleep(80);
            }
        }
    }

    public static void main(String[] args) {
        int port = DEFAULT_PORT;
        for (int i = 0; i < args.length; i++) {
            if (args[i].equals("--frames")) sendFrames = true;
            if (args[i].equals("--port") && i + 1 < args.length) {
                try { port = Integer.parseInt(args[i + 1]); } catch (Exception ignored) {}
            }
        }
        try {
            // Keep display awake via binder only.  Spawning the settings/svc/
            // input shell wrappers here starts three extra ART processes under
            // TCG and steals CPU for 20-30s right when the host first connects.
            try { injectKey(224); } catch (Throwable ignored) {}
            ServerSocket ss = new ServerSocket();
            ss.setReuseAddress(true);
            ss.bind(new InetSocketAddress("0.0.0.0", port));
            while (true) {
                final Socket s = ss.accept();
                final long gen = ++generation;
                Socket old;
                synchronized (SEND_LOCK) {
                    old = client;
                    client = s;
                }
                if (old != null) {
                    try { old.close(); } catch (Exception ignored) {}
                }
                Thread st = new Thread(() -> {
                    try {
                        serve(s, gen);
                    } catch (Throwable t) {
                        System.err.println("serve end: " + t + " tasksErr=" + lastTaskError);
                        System.err.flush();
                    } finally {
                        synchronized (SEND_LOCK) {
                            if (client == s) { client = null; }
                        }
                        try { s.close(); } catch (Exception ignored) {}
                    }
                }, "bridge-serve");
                st.setDaemon(true);
                st.start();
            }
        } catch (Throwable e) {
            e.printStackTrace();
        }
    }
}
