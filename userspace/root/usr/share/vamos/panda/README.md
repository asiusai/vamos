# Bundled Panda H7 firmware

Used only by `vamos-hardware panda-wake` when no stack owns the Panda and the
STM32H7 is blank (ROM bootloader) or stuck in bootstub, so pairing speech and
audio work out of the box before openpilot is installed. An already-flashed
Panda running app firmware is never overwritten.

- Source: `https://github.com/asiusai/panda` (MIT License)
- Commit: `3e310e9424bbfc547717ee5b8913c72c07c9ea1a`
- Build: `scons -u panda/board/obj/bootstub.panda_h7.bin panda/board/obj/panda_h7.bin.signed`
- `bootstub.panda_h7.bin`: `579134f13f7c3340a1ec9b9ee90333799291cf2de983da5fa8d13f8fbc06a8a2`
- `panda_h7.bin.signed`: `63def6062208661b4c55b1512a5bea70df48e5e37581e210f6ba07ed6f93a5a6`
