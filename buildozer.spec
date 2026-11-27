[app]
title = Contraction Timer
package.name = contractiontimer
package.domain = org.example
source.dir = .
source.include_exts = py,png,jpg,kv,atlas,txt
source.exclude_dirs = .venv,bin,.buildozer
version = 0.1
requirements = python3,kivy==2.3.1,filetype,certifi
android.permissions = INTERNET
orientation = portrait
fullscreen = 0
android.api = 35
android.archs = arm64-v8a
android.allow_backup = True
p4a.branch = v2024.01.21

[buildozer]
log_level = 2
warn_on_root = 1
