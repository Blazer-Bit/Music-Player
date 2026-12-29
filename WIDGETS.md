# Desktop widget contract

`WidgetManager` owns settings and live instance lifecycles on the GUI thread.
It has no playback or monitor logic. The application continues to own shared
playback, lyrics, waveform and artwork services. Widgets receive those services
from their creator and subscribe to the existing controller.

The existing JSON config contains:

```json
{
  "widgets": {
    "version": 1,
    "instances": {
      "desktop_overlay": {
        "type": "desktop_overlay",
        "visible": true,
        "scale": 1.0,
        "opacity": 1.0,
        "topmost": true,
        "locked": false,
        "placement": {
          "version": 1,
          "monitor": "DISPLAY_NAME",
          "x_ratio": 0.5,
          "y_ratio": 0.5,
          "width": 332,
          "height": 96
        },
        "settings": {
          "waveform_visible": false,
          "lyrics_visible": false,
          "collapsed": false,
          "header_order": ["art", "metadata"],
          "lower_order": ["waveform", "lyrics"]
        }
      },
      "desktop_lyrics": {
        "type": "desktop_lyrics",
        "visible": false,
        "scale": 1.0,
        "opacity": 1.0,
        "topmost": true,
        "locked": false,
        "placement": {
          "version": 1, "monitor": "DISPLAY_NAME", "x_ratio": 0.5, "y_ratio": 0.5,
          "width": 460, "height": 170
        },
        "settings": {
          "mode": "Compact", "font_family": "Segoe UI", "font_size": 14,
          "text_color": "#dddddd", "active_color": "#65c8ff", "inactive_color": "#999999",
          "background_color": "#202020", "background_opacity": 1.0,
          "alignment": "center", "visible_lines": 5, "line_spacing": 5, "show_neighbor": true}
      }
    }
  }
}
```

The instance map key is the stable ID; several IDs may use the same type.
Missing dimensions and ratios are `null`. Widgets choose their default sizes.
The overlay still derives size from its scale and visible modules; it does not
restore an obsolete saved width over those calculated dimensions.

`get_settings(id)` returns a deep, validated copy. `update_settings(id, changes)`
merges common fields and the placement/settings dictionaries (one level), then
requests a debounced application save only when data changed. Unknown keys are
retained. Nested widget-specific values are opaque and should be supplied whole
when changed. Current common scale/opacity ranges match the existing overlay:
0.75–1.5 and 0.6–1.0.

Create a window with `show()`, `hide()`, and idempotent `close()` methods, then
`register(id, window, widget_type)`. Duplicate live IDs raise `ValueError`.
`get_widget(id)` looks up a live window. `show(id)` requires registration;
`hide(id)` can also persist hidden state before a window exists. `unregister(id)`
closes the window, marks it hidden, and keeps settings for recreation. Manager
`close()` closes all windows once, attempts remaining closes if one fails, and
preserves visibility for the next application launch. A widget's close method
must cancel timers, unsubscribe and release its own resources.

Use `overlay_placement.save_layout` and `restore_rect` with the placement
dictionary for geometry; keep using its monitor enumeration and clamping.
No additional coordinate system is needed. Save width/height from the actual
rectangle, and pass the appropriate dimensions to `restore_rect`.

Legacy `overlay_layout` and `overlay_visible` seed the `desktop_overlay` record.
Existing new-schema values take precedence. Unknown legacy layout options move
into `settings`. The application also writes the legacy keys for compatibility,
and preserves unknown root configuration keys. Migration does not write on load;
the normal atomic config save persists it. The overlay adapter translates the
record to/from its existing flat layout callbacks without changing its view.

Future schema versions require explicit migrations before changing semantics.
Unrecognized document fields and version values are retained by this phase;
it does not interpret features from newer versions.

`desktop_lyrics` is the first independent widget. Its default instance ID is
`desktop_lyrics`; additional instances can use another stable ID with the same
`type`. It receives the application's existing `LyricsService`, controller and
per-track lyric-offset map. Normal requests for the same active track share one
in-flight service lookup. Manual online searches and selected matches notify all
open lyrics consumers after `LyricsService.drain()` runs on the Tk thread.

## Standalone artwork

`DesktopArtwork` uses type `desktop_artwork` and default ID `desktop_artwork`.
View → Show Desktop Artwork creates/reuses that instance. Right-click opens
appearance, opacity, topmost, lock/unlock and hide controls. Drag anywhere on
the artwork and use the lower-right grip to resize; locking disables both.
Double-click toggles playback through the existing controller, including when
locked. Minimal mode hides its grip when the pointer leaves the window and
reveals it on entry. All modes use custom borderless controls so locking also
prevents native title-bar dragging. The context menu remains accessible.

An example record (common opacity remains 0.6–1.0):

```json
{
  "type": "desktop_artwork", "visible": true,
  "scale": 1.0, "opacity": 0.8, "topmost": true, "locked": false,
  "placement": {
    "version": 1, "monitor": "DISPLAY_NAME", "x_ratio": 0.5, "y_ratio": 0.5,
    "width": 300, "height": 300
  },
  "settings": {
    "mode": "Square", "corner_radius": 24,
    "border_visible": false, "border_thickness": 2, "border_color": "#ffffff",
    "background_visible": true, "background_color": "#202020", "fit_mode": "Contain"
  }
}
```

Modes are Square, Rounded, Disc (circle), and Minimal. Contain preserves the
complete source aspect ratio inside a square; Cover fills that square using a
center crop without distortion. A rectangular window centers the square image.
Corner radius is 0–200 pixels; border thickness is 0–20 pixels. Invalid modes,
colors, booleans and numbers revert to defaults; unknown appearance keys survive.

The widget subscribes to `PlaybackController.subscribe_state`. Track generation,
normalized path, size and mtime identify each request. `ArtworkService.request`
prepares an image up to 1200 pixels using its existing worker and bounded raw/
rendered-byte cache. The application's existing `drain()` delivers it on the GUI
thread. Each instance holds one decoded prepared image and one Tk image; it has
no independent media cache or extraction code. View-layer Pillow operations fit,
mask and draw the border. Resize processing is debounced by 80 ms and never
extracts metadata again. Identical render state is skipped; there is no idle
redraw timer or position subscription. The shared serial worker reuses raw bytes
for simultaneous consumers. The service API and existing consumers are unchanged.

Cancelled requests, hidden/closed windows, changed request serials and mismatched
track generations reject late callbacks. Missing/corrupt artwork or unavailable
Pillow/metadata support shows "No artwork"; stopped playback shows "Nothing
playing". Hide cancels callbacks and releases image references; close also
unsubscribes. Manager shutdown preserves visibility. Pending artwork geometry
is flushed before the application's final configuration save.

Additional stable IDs can have type `desktop_artwork`, with independent sizes,
positions, appearance and common settings. Visible artwork records, including
custom IDs, are restored at startup. Shared playback and artwork services remain
owned by the application. Closing/hiding artwork does not stop playback; the
window is not transient to the main player, so minimizing it does not hide artwork.

Size defaults to 300×300 and custom resizing is bounded to 96–1200 pixels per
axis. Geometry uses `save_layout`, `restore_rect`, `monitor_for_rect` and
`clamp_rect`, including monitor-relative ratios and negative desktop coordinates.
Restoration limits dimensions to the selected work area before applying the
existing placement calculation. Missing monitors recover to the primary work
area. Show/reopen rechecks current monitors; drag/resize persistence also clamps.
There is no continuous monitor-disconnection watcher while the window is idle.
The application already enables per-monitor DPI awareness.

Tk limitations: the image's rounded/circular mask is rendered by Pillow, but
the native window itself remains rectangular. Background-off uses Windows Tk's
color-key transparency (`#010203`); that exact artwork color can also become
transparent, edge pixels may have a fringe, and transparent areas are not drag
targets. Platforms without color-key support retain the configured background.
Tk window alpha affects the entire widget. Images larger than 1200 pixels are
downsampled once; enlarging beyond that bound is intentionally unsupported.

Native shadows and progress rings are deferred. Shadows need platform-specific
window handling; progress outlines across the square, rounded and circular modes
need additional geometry and update logic. Neither is required for the static
artwork view. Mouse-wheel resizing is omitted to prevent accidental changes.

### Size presets and recovery

Right-click → Size presets offers Small (160×160), Medium (256×256), Large
(384×384), and Extra Large (512×512), expressed in logical pixels at 96 DPI.
`overlay_placement.window_dpi_scale` reads the current window's Windows DPI;
Tk's reported DPI is the fallback when the Windows API is unavailable. The target
is converted to physical pixels, bounded by the 1200-pixel rendering limit and
both dimensions of the current monitor work area, then kept square and clamped
visible. No artwork request or metadata extraction is made by either control.
Normal grip resizing remains available when unlocked.

Right-click → Reset Placement centers the current physical size on the monitor
containing the window's center. An offscreen window uses the saved monitor if
available, otherwise the existing primary-monitor restoration policy. Oversized
dimensions shrink to the work area. Both actions persist immediately through
`WidgetManager` and retain mode, fit, appearance, opacity, topmost and lock state.
Intentional menu actions work while locked; the lock still blocks accidental
dragging and grip resizing.

View → Reset Desktop Artwork Placement shows/creates the default instance and
centers it, providing recovery even when its borderless window is entirely
offscreen or hidden. Other instances have their own context-menu controls.

## Independent playback controls

`DesktopControls` uses default instance ID and type `desktop_controls`.
View → Show Desktop Controls lazily creates/reuses that instance. All four
desktop windows can remain open together. View → Reset Desktop Controls Placement
shows and centers the default instance, including when previously hidden,
offscreen or locked. Additional stable IDs with the same type restore when their
saved visibility is true and retain independent appearance, geometry and common
settings. All use the application's existing `PlaybackController` object.

Layouts:

- **Horizontal** (default): previous/play-pause/next and mute; optional seek
  slider, elapsed/total time, volume slider and shuffle/repeat buttons. Sliders
  occupy separate flexible rows below transport to avoid cramped overlapping
  controls. The window has a content-derived minimum size.
- **Compact**: previous/play-pause/next with optional thin progress bar.
- **Vertical**: stacked transport and mute, optional shuffle/repeat, and optional
  thin progress bar. No vertical sliders are introduced.

The context menu always provides mute/unmute, volume adjustment and Stop playback,
including layouts where ancillary sliders/buttons are concealed. The header's
dedicated drag strip moves the window; playback buttons and sliders never initiate
window dragging. The lower-right grip resizes it when unlocked. Locking hides the
grip and blocks dragging while transport, seeking and menu controls remain active.
Right-click or the header's ⋮ button opens settings. Opacity uses the existing
60–100% common range; topmost and lock are also common manager fields.

Example instance record:

```json
{
  "type": "desktop_controls", "visible": true,
  "scale": 1.0, "opacity": 1.0, "topmost": true, "locked": false,
  "placement": {
    "version": 1, "monitor": "DISPLAY_NAME", "x_ratio": 0.5, "y_ratio": 0.5,
    "width": 460, "height": 180
  },
  "settings": {
    "layout": "Horizontal", "background_color": "#202020",
    "background_visible": true, "accent_color": "#65c8ff",
    "button_color": "#333333", "icon_size": 16, "control_spacing": 6,
    "show_progress": true, "show_volume": true, "show_time": true,
    "show_shuffle": false, "show_repeat": false
  }
}
```

Icon size is 10–28 points, spacing 0–16 pixels. Colors are validated by Tk; invalid
known values return to defaults and unknown future settings survive. Layout and
module changes resize naturally to fit; color/opacity changes preserve geometry.
Compact/Vertical retain the Horizontal-only time/volume preferences for switching
back. Widget-specific volume is never stored: the volume control reflects the
shared player volume and mute backup semantics.

Visible instances subscribe once each to `subscribe_state` and `subscribe_position`.
Notifications are synchronous on the existing controller's caller thread: all
application commands and its existing poll are on the Tk GUI thread. No new
event dispatcher, worker, polling timer or timeline clock is created. Position
notifications update existing variables and progress geometry only; controls are
created once, not rebuilt for every notification.

Pointer seeking uses the same generation-checked preview/commit pattern as the
overlay. Press/motion preview locally; live position notifications do not override
the drag. Release commits exactly one `controller.seek` and then returns to the
confirmed snapshot, including after a failed seek. Track changes, stop, hide or
layout changes discard the preview. Unknown/non-positive/non-finite duration
disables seeking and shows `--:--`, with no invented duration. Left/Right seek five
seconds; Home/End seek to the bounds when duration is known. Native slider
pointer bindings are replaced for seeking so trough clicks seek directly and
do not start Tk's repeating step behavior. Volume uses the native slider with
synchronization and equality guards to avoid deferred feedback commands.

Hide persists geometry, cancels pending saves, discards drags and unsubscribes both
listeners. Reopen restores/clamps geometry, resubscribes and replays current state.
Close additionally destroys Tk resources and is idempotent. Neither stops playback.
The window is not transient to the main player; it remains usable while the main
window is minimized. Manager shutdown preserves next-start visibility; pending
controls dimensions are flushed before the final application save.

Placement uses existing monitor discovery, relative ratios, physical-pixel geometry
and per-monitor DPI awareness. `center_rect` is a small shared extraction of the
existing artwork centering/recovery policy, also used by artwork Reset Placement.
It delegates selection/restoration to the existing placement functions and bounds
dimensions to the selected work area. No new monitor system or widget base class
is introduced.

Tk limitations: the host remains rectangular and opaque. Background-off suppresses
the contrasting pane by using the button color as the host background; it does
not provide transparent/click-through pixels. Window alpha affects all children.
Unicode icon appearance depends on installed font fallback. Very small work areas
should use Compact or Vertical, especially with enlarged icons and optional buttons.
Full themes, layout presets, custom vertical sliders, click-through and additional
media integrations are deferred.

## Standalone now-playing metadata

`DesktopMetadata` uses type/default ID `desktop_metadata`. View → Show Desktop
Metadata creates or reuses it; Reset Desktop Metadata Placement also shows a
hidden instance, including when locked. All five desktop widgets can coexist.
Additional stable IDs with this type restore automatically when marked visible.

The view uses only `PlaybackSnapshot.track`: title, artist and album already
exist in `TrackSnapshot`. Missing title falls back to the filename stem; missing
artist shows `Unknown artist`; missing album is omitted. Stopped/empty playback
shows `Nothing playing`, even with a populated queue or a main-window preview
selection. Pause retains metadata. Queue metadata refreshes update the view even
without a generation change. No file parsing, extraction service, position
subscription, playback timer, thread or separate selection state is introduced.

Layouts preserve window dimensions and playback:

- Stacked (default): title, artist, optional available album.
- Compact: one `Title — Artist` line.
- Minimal: title and optional artist subtitle (`show_artist`).

The context menu and persistent settings dictionary support `font_family`
(default Segoe UI), `title_size`/`artist_size`/`album_size` (18/12/10 points,
validated 8–48), `title_weight` (bold/normal), `title_color`/`artist_color`/
`album_color`, `alignment` (left/center/right), `line_spacing` (0–24 logical pixels,
default 5), `background_color`, `background_visible`, `layout`, `show_album`,
`show_artist` and `show_icon`. Colors and known values are validated; unknown
future options survive. Common visibility, opacity (60–100%), topmost, locked,
scale and placement fields remain managed by `WidgetManager` in
`widgets.instances.<stable ID>`. No additional configuration file is used.

Text is single-line, measured and ellipsized to available width. Canvas items and
fonts are reused. Saved physical-pixel dimensions do not grow with content or
layout changes; default size is 360×160 logical pixels. Typography and padding use
the window's DPI and common scale. Restoration establishes the destination
monitor before enforcing DPI-dependent sizing limits. Tiny windows fit the title
and omit subtitle/album rows that cannot fit; requested font settings are retained.
No marquee or idle animation runs. Unchanged source metadata does not normalize
or redraw; resize requests are coalesced into one Tk idle callback.

The header drag strip and unlocked lower-right resize grip follow established
interactions. Right-click anywhere or use the header ⋮ button for settings; these
remain accessible while locked or with the background off. Background-off uses
the opaque neutral host color, not native transparency or click-through. Alpha
affects the entire rectangular window; installed font/glyph fallback varies.

Geometry restoration, clamping, monitor removal recovery and centered Reset
Placement reuse `overlay_placement` directly. Hide saves placement, cancels pending
render/save callbacks and unsubscribes state. Reopen replays current state once;
repeated show does not duplicate listeners. Close is idempotent. Instances have
independent settings and geometry but share the application's sole controller.
Main-window minimization does not hide the widget; hiding/closing it does not stop
playback. Shutdown flushes pending metadata geometry before saving configuration,
then releases subscriptions and Tk windows through the manager.

Manual smoke testing remains important for real mixed-DPI transitions, monitor
disconnect/reconnect, unusual installed fonts, icon fallback, and drag/resize
ergonomics. Layout presets, grouped movement and full shared themes remain deferred.
