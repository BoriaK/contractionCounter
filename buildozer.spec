[app]
title = Contraction Timer
package.name = contractiontimer
package.domain = org.example
source.dir = .
source.include_exts = py,png,jpg,kv,atlas
source.exclude_dirs = .venv,bin,.buildozer
version = 0.1
requirements = python3,kivy==2.3.1
orientation = portrait
fullscreen = 0
android.archs = arm64-v8a
android.allow_backup = True

[buildozer]
log_level = 2
warn_on_root = 1
