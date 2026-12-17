# VRay for Blender command line parameters

[Home](../README.md)


These parameters are only meant to be used by developers.

V-Ray parameters should be added to the Blender's command line separated from Blender's native parameters by a double-dash:

`blender.exe --blender_arg1 --blender_arg2 -- --vray_arg1 --vray_arg2`

### V-Ray for Blender command line parameters:

`--vray-debug-ui` 
  * mark VRay UI panels using an asterisk (*) after the name
  * make visible some developer-only UI
  * enable writing of VRayZmqServer log to the default location (USER_TEMP/vray_blender)

`--vray-server-folder path_to_folder`
  * change the location of VRayZmqServer

`--dumpInfoLog path_to_folder`
  * enable writing of VRayZmqServer log to the specified location

`--vray-save-with blender|vray`
  * headless mode only - select which application saves the render output
  * applied to all scenes when the .blend file is loaded, so the file has to be passed on the command line
  * `blender` also turns on Save Render. Blender handles `-o`, `-F`, `-f`, `-a`, `-s` and `-e` itself
  * with `vray`, `-a` on a scene whose compositor has a File Output node renders one V-Ray job per
    frame, so that the node writes every frame. The scene has to use the frame range, not a frames list
  * example:
    * `blender.exe -b scene.blend -o //render/frame_#### -a -- --vray-save-with blender`

`--vray-with-all-features`
  * force-enable every feature flag, ignoring the per-feature defaults defined in `features.py`
  * takes no value
  * without this flag, the per-feature defaults in `features.py` are used
  * a disabled feature is hidden from the UI and from Blender's F3 operator search; its code stays in the addon
  * example:
    * `blender.exe -- --vray-with-all-features`