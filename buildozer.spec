[app]
title = Nova Assistant
package.name = novaassistant
package.domain = org.nova
source.dir = .
source.include_exts = py,png,jpg,kv,atlas,json
version = 1.0
requirements = python3,kivy==2.3.0,requests==2.31.0,urllib3==1.26.18,chardet==5.2.0,idna,certifi,pyjnius,android
orientation = portrait
fullscreen = 0

android.permissions = INTERNET
android.api = 33
android.minapi = 24
android.ndk = 25b
android.archs = arm64-v8a
android.accept_sdk_license = True

p4a.branch = v2024.01.21

[buildozer]
log_level = 2
warn_on_root = 1
