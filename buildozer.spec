[app]
title = Mobisochrone
package.name = mobisochrone
package.domain = ch.humbp
source.dir = .
source.include_exts = py,html,txt
source.exclude_dirs = .github,.git,humbp,bin,__pycache__
version = 0.1
requirements = python3,kivy==2.3.0,certifi,openssl,pyjnius,android
orientation = portrait
fullscreen = 0
android.permissions = INTERNET,ACCESS_FINE_LOCATION,ACCESS_COARSE_LOCATION
android.api = 33
android.ndk = 25b
p4a.branch = v2024.01.21
android.minapi = 24
android.archs = arm64-v8a
android.accept_sdk_license = True
android.allow_backup = False
android.extra_manifest_application_arguments = ./extra_manifest_application_arguments.xml

[buildozer]
log_level = 2
warn_on_root = 1
