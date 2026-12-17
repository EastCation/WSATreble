"""Device execution engines.

Routing (by firmware ABI):
  * x86 / x86_64  -> ``wsa-native``  : the native Windows Subsystem for Android
  * arm64-v8a     -> ``emulator-arm64`` : QEMU ARM64 (Android Emulator engine, TCG)
  * fallback      -> ``emulator-x86_64`` (advanced; WHPX-accelerated emulator)
"""
from .base import Engine, EngineError  # noqa: F401
