"""ssr-full-factory-reset: reset a Juniper Session Smart Router (128T) to a pristine state.

The tool writes a clean IBU image (``*.ibu-v1.tar``) to the inactive image
volume of an image-based SSR installation using ``/usr/libexec/unpacker.sh``,
marks that volume as the next boot image in GRUB and reboots. Unlike a regular
ember upgrade, no configuration, persistent data or RPM packages are carried
over to the new image.

Only the Python standard library is required. ``requests`` (pre-installed on
SSR) is used for HTTP downloads when available.

The code intentionally stays compatible with Python 3.6 (EL7-based SSR
releases) as well as Python 3.9+ (EL9-based SSR releases).
"""

__version__ = "1.4.0"
