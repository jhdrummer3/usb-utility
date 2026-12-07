{ pkgs ? import <nixpkgs> { } }:

let
  runtimeTools = [
    pkgs.util-linux
    pkgs.dosfstools
    pkgs.exfatprogs
    pkgs.ntfs3g
    pkgs.hfsprogs
    pkgs.dmg2img
    pkgs._7zz
    pkgs.ms-sys
    pkgs.wimlib
    pkgs.e2fsprogs
    pkgs.coreutils
    pkgs.systemd
  ];
in
pkgs.python3Packages.buildPythonApplication {
  pname = "usb-utility";
  version = "1.1.0";
  format = "other";
  src = pkgs.lib.cleanSource ./.;
  nativeBuildInputs = [ (pkgs.wrapGAppsHook3 or pkgs.wrapGAppsHook) pkgs.gobject-introspection ];
  buildInputs = [ pkgs.gtk3 pkgs.at-spi2-core pkgs.gsettings-desktop-schemas ];
  propagatedBuildInputs = [ pkgs.python3Packages.pygobject3 ];
  dontWrapGApps = true;
  doCheck = true;
  checkPhase = "python3 tests/test_usb_core.py";
  installPhase = ''
    for f in usb_core usb_macos usb_demo usb_cli; do
      install -Dm644 $f.py $out/${pkgs.python3.sitePackages}/$f.py
    done
    install -Dm755 usb_utility.py $out/bin/usb-utility
    install -Dm755 usb_utility_helper.py $out/bin/usb-utility-helper
    install -Dm644 usb-utility.desktop $out/share/applications/usb-utility.desktop
  '';
  preFixup = ''
    makeWrapperArgs+=(
      "''${gappsWrapperArgs[@]}"
      --set USB_UTILITY_HELPER "$out/bin/usb-utility-helper"
      --prefix PATH : "${pkgs.lib.makeBinPath runtimeTools}"
    )
  '';
  meta = {
    description = "Accessible graphical utility to write ISO/IMG/DMG images (including Windows NTFS+UEFI) and restore USB drives to factory settings";
    mainProgram = "usb-utility";
  };
}
