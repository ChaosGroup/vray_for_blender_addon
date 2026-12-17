# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later



from vray_blender.ui import classes


def register():
    from bl_ui import properties_texture
    for member in dir(properties_texture):
        subclass = getattr(properties_texture, member)
        try:
            subclass.COMPAT_ENGINES.add(classes.VRAY_RENDER_ENGINE)
        except Exception:
            pass
    del properties_texture


def unregister():
    from bl_ui import properties_texture
    for member in dir(properties_texture):
        subclass = getattr(properties_texture, member)
        try:
            subclass.COMPAT_ENGINES.remove(classes.VRAY_RENDER_ENGINE)
        except Exception:
            pass
    del properties_texture
