"""Independent artwork view; all media work remains in ArtworkService."""
from __future__ import annotations

import io
import math
import tkinter as tk
from tkinter import colorchooser, simpledialog

from overlay_resources import ArtworkService, Image
from overlay_placement import (MonitorWorkArea, Rect, clamp_rect, center_rect, monitor_for_rect,
                               monitor_work_areas, restore_rect, save_layout, window_dpi_scale)
from playback_controller import PlaybackController, PlaybackSnapshot
from widget_manager import WidgetManager

MODES = ('Square', 'Rounded', 'Disc', 'Minimal')
SIZE_PRESETS = {'Small': 160, 'Medium': 256, 'Large': 384, 'Extra Large': 512}
DEFAULT_APPEARANCE = {
    'mode': 'Square', 'corner_radius': 24, 'border_visible': False,
    'border_thickness': 2, 'border_color': '#ffffff',
    'background_visible': True, 'background_color': '#202020', 'fit_mode': 'Contain',
}


def validate_appearance(raw, color_valid):
    source = raw if isinstance(raw, dict) else {}
    result = {**DEFAULT_APPEARANCE, **source}
    for key, choices in (('mode', MODES), ('fit_mode', ('Contain', 'Cover'))):
        if source.get(key) not in choices:
            result[key] = DEFAULT_APPEARANCE[key]
    for key in ('border_visible', 'background_visible'):
        if not isinstance(source.get(key), bool):
            result[key] = DEFAULT_APPEARANCE[key]
    for key, maximum in (('corner_radius', 200), ('border_thickness', 20)):
        try:
            number = float(source.get(key, DEFAULT_APPEARANCE[key]))
            result[key] = round(max(0, min(maximum, number))) if math.isfinite(number) else DEFAULT_APPEARANCE[key]
        except (TypeError, ValueError, OverflowError):
            result[key] = DEFAULT_APPEARANCE[key]
    for key in ('border_color', 'background_color'):
        if not isinstance(source.get(key), str) or not color_valid(source[key]):
            result[key] = DEFAULT_APPEARANCE[key]
    return result


def prepare_display(source, side, appearance, border_rgb):
    """Small view-layer fit/mask operation over an already prepared source."""
    from PIL import ImageDraw, ImageOps
    side = max(1, side)
    resampling = getattr(Image, 'Resampling', None)
    resample = resampling.LANCZOS if resampling else Image.LANCZOS
    fit = ImageOps.fit if appearance['fit_mode'] == 'Cover' else ImageOps.contain
    fitted = fit(source, (side, side), method=resample)
    output = Image.new('RGBA', (side, side))
    output.alpha_composite(fitted.convert('RGBA'), ((side - fitted.width) // 2, (side - fitted.height) // 2))
    mask = Image.new('L', (side, side))
    draw = ImageDraw.Draw(mask)
    bounds = (0, 0, side - 1, side - 1)
    mode = appearance['mode']
    if mode == 'Disc':
        draw.ellipse(bounds, fill=255)
    elif mode == 'Rounded':
        draw.rounded_rectangle(bounds, radius=min(side // 2, appearance['corner_radius']), fill=255)
    else:
        draw.rectangle(bounds, fill=255)
    from PIL import ImageChops
    output.putalpha(ImageChops.multiply(output.getchannel('A'), mask))
    if appearance['border_visible'] and appearance['border_thickness']:
        border = ImageDraw.Draw(output)
        width = min(side // 2, appearance['border_thickness'])
        if mode == 'Disc':
            border.ellipse(bounds, outline=border_rgb, width=width)
        elif mode == 'Rounded':
            border.rounded_rectangle(bounds, radius=min(side // 2, appearance['corner_radius']), outline=border_rgb, width=width)
        else:
            border.rectangle(bounds, outline=border_rgb, width=width)
    return output


class DesktopArtwork(tk.Toplevel):
    MIN_SIZE = 96
    MAX_SIZE = 1200

    def __init__(self, root: tk.Tk, widget_id: str, manager: WidgetManager,
                 controller: PlaybackController, artwork: ArtworkService, on_hide):
        super().__init__(root)
        self.withdraw()
        self.widget_id, self.manager = widget_id, manager
        self.controller, self.artwork, self._on_hide = controller, artwork, on_hide
        self._settings = manager.get_settings(widget_id)
        self.appearance = validate_appearance(self._settings['settings'], self._valid_color)
        self._closed = self._placed = False
        self._request = self._identity = self._source = self._photo = None
        self._serial = 0
        self._save_job = self._render_job = None
        self._drag_origin = self._resize_origin = None
        self._message = 'Nothing playing'
        self._render_key = None
        self.title('Desktop Artwork')
        # Custom geometry controls make locking effective in every mode.
        self.overrideredirect(True)
        self.protocol('WM_DELETE_WINDOW', on_hide)
        self.minsize(self.MIN_SIZE, self.MIN_SIZE)
        self.canvas = tk.Canvas(self, highlightthickness=0, borderwidth=0)
        self.canvas.pack(fill='both', expand=True)
        self.resize_grip = tk.Label(self, text='◢', cursor='size_nw_se', fg='#aaaaaa')
        for target in (self.canvas,):
            target.bind('<ButtonPress-1>', self._start_drag)
            target.bind('<B1-Motion>', self._drag)
            target.bind('<ButtonRelease-1>', self._end_interaction)
            target.bind('<Double-Button-1>', lambda event: self.controller.toggle_pause())
        self.resize_grip.bind('<ButtonPress-1>', self._start_resize)
        self.resize_grip.bind('<B1-Motion>', self._resize)
        self.resize_grip.bind('<ButtonRelease-1>', self._end_interaction)
        self.canvas.bind('<Enter>', lambda event: self._show_grip())
        self.bind('<Leave>', self._leave_window)
        self.bind('<Configure>', self._configure_changed)
        self._menu = self._build_menu()
        for target in (self, self.canvas, self.resize_grip):
            target.bind('<Button-3>', self._popup)
        self._apply_appearance()
        self._unsubscribe_state = controller.subscribe_state(self._on_state)

    def _valid_color(self, value):
        try:
            self.winfo_rgb(value)
            return True
        except tk.TclError:
            return False

    def _monitors(self):
        return monitor_work_areas() or [MonitorWorkArea('PRIMARY', 0, 0,
                self.winfo_screenwidth(), self.winfo_screenheight(), True)]

    def _cancel_request(self):
        self.artwork.cancel(self._request)
        self._request = None
        self._serial += 1

    def _on_state(self, state: PlaybackSnapshot):
        if self._closed or self.state() == 'withdrawn':
            return
        track = state.track
        identity = ((state.track_generation, track.normalized_path, track.file_size, track.mtime_ns)
                    if track is not None else None)
        if identity == self._identity:
            return
        self._cancel_request()
        self._identity = identity
        self._source = self._photo = None
        self._render_key = None
        self._message = 'Nothing playing' if track is None else 'Loading…'
        self._schedule_render()
        if track is None or self.state() == 'withdrawn':
            return
        serial = self._serial

        def delivered(data):
            current = self.controller.snapshot()
            if (self._closed or self.state() == 'withdrawn' or serial != self._serial
                    or identity != self._identity or current.track_generation != identity[0]):
                return
            self._request = None
            self._message = 'No artwork'
            if data and Image is not None:
                try:
                    with Image.open(io.BytesIO(data)) as image:
                        self._source = image.convert('RGBA')
                    self._message = ''
                except Exception:
                    self._source = None
            self._render_key = None
            self._schedule_render()

        # One bounded prepared source per active view; resizing never rereads metadata.
        self._request = self.artwork.request(track.path, track.file_size, track.mtime_ns,
                                              self.MAX_SIZE, delivered)

    def _schedule_render(self):
        if self._closed or self.state() == 'withdrawn':
            return
        if self._render_job:
            self.after_cancel(self._render_job)
        self._render_job = self.after(80, self._render)

    def _render(self):
        if self._render_job:
            self.after_cancel(self._render_job)
        self._render_job = None
        if self._closed or self.state() == 'withdrawn':
            return
        width, height = self.canvas.winfo_width(), self.canvas.winfo_height()
        side = min(self.MAX_SIZE, max(1, min(width, height)))
        key = (width, height, self._serial, tuple((k, self.appearance[k]) for k in DEFAULT_APPEARANCE), self._message)
        if key == self._render_key:
            return
        self._render_key = key
        self.canvas.delete('all')
        self._photo = None
        if self._source is not None:
            try:
                from PIL import ImageTk
                rgb = tuple(value // 257 for value in self.winfo_rgb(self.appearance['border_color']))
                image = prepare_display(self._source, side, self.appearance, (*rgb, 255))
                self._photo = ImageTk.PhotoImage(image, master=self)
                self.canvas.create_image(width // 2, height // 2, image=self._photo)
                return
            except Exception:
                self._message = 'No artwork'
        self.canvas.create_text(width // 2, height // 2, text=self._message,
                                fill='#aaaaaa', font=('Segoe UI', 11), width=max(1, width - 16))

    def _apply_appearance(self):
        background = self.appearance['background_color']
        transparent = not self.appearance['background_visible']
        # Windows Tk supports a color key, not per-pixel window alpha.
        if transparent:
            background = '#010203'
        try:
            self.attributes('-transparentcolor', background if transparent else '')
        except tk.TclError:
            background = self.appearance['background_color']
        self.canvas.configure(bg=background)
        self.configure(bg=background)
        self.resize_grip.configure(bg=background)
        self.attributes('-alpha', self._settings['opacity'])
        self.attributes('-topmost', self._settings['topmost'])
        if self._settings['locked'] or self.appearance['mode'] == 'Minimal':
            self.resize_grip.place_forget()
        else:
            self.resize_grip.place(relx=1, rely=1, anchor='se')
        self._render_key = None
        self._schedule_render()

    def _show_grip(self):
        if not self._settings['locked']:
            self.resize_grip.place(relx=1, rely=1, anchor='se')

    def _leave_window(self, event):
        if (self.appearance['mode'] == 'Minimal' and not self._resize_origin
                and not (self.winfo_x() <= event.x_root < self.winfo_x() + self.winfo_width()
                         and self.winfo_y() <= event.y_root < self.winfo_y() + self.winfo_height())):
            self.resize_grip.place_forget()

    def set_option(self, key, value):
        self.appearance = validate_appearance({**self.appearance, key: value}, self._valid_color)
        self.manager.update_settings(self.widget_id, {'settings': self.appearance})
        self._apply_appearance()

    def set_mode(self, mode):
        self.set_option('mode', mode)

    def set_opacity(self, value):
        self.manager.update_settings(self.widget_id, {'opacity': value})
        self._settings['opacity'] = self.manager.get_settings(self.widget_id)['opacity']
        self._apply_appearance()

    def set_topmost(self, value):
        self._settings['topmost'] = bool(value)
        self.manager.update_settings(self.widget_id, {'topmost': bool(value)})
        self._apply_appearance()

    def set_locked(self, value):
        self._settings['locked'] = bool(value)
        self._drag_origin = self._resize_origin = None
        self.manager.update_settings(self.widget_id, {'locked': bool(value)})
        self._apply_appearance()

    def _ask_number(self, key, maximum):
        value = simpledialog.askinteger(key.replace('_', ' ').title(), 'Value',
            initialvalue=self.appearance[key], minvalue=0, maxvalue=maximum, parent=self)
        if value is not None:
            self.set_option(key, value)

    def _choose_color(self, key):
        color = colorchooser.askcolor(self.appearance[key], parent=self)[1]
        if color:
            self.set_option(key, color)

    def _ask_opacity(self):
        value = simpledialog.askfloat('Widget opacity', 'Opacity (60–100%)',
            initialvalue=self._settings['opacity'] * 100, minvalue=60, maxvalue=100, parent=self)
        if value is not None:
            self.set_opacity(value / 100)

    def _build_menu(self):
        menu = tk.Menu(self, tearoff=False)
        sizes = tk.Menu(menu, tearoff=False)
        for name, side in SIZE_PRESETS.items():
            sizes.add_command(label=f'{name}: {side} × {side}', command=lambda selected=name: self.set_size_preset(selected))
        menu.add_cascade(label='Size presets', menu=sizes)
        menu.add_command(label='Reset Placement', command=self.reset_placement)
        menu.add_separator()
        for key, choices in (('mode', MODES), ('fit_mode', ('Contain', 'Cover'))):
            submenu = tk.Menu(menu, tearoff=False)
            for value in choices:
                submenu.add_command(label=value, command=lambda k=key, v=value: self.set_option(k, v))
            menu.add_cascade(label=key.replace('_', ' ').title(), menu=submenu)
        for key in ('border_visible', 'background_visible'):
            menu.add_command(label='Toggle ' + key.replace('_visible', ''),
                command=lambda k=key: self.set_option(k, not self.appearance[k]))
        for key in ('border_color', 'background_color'):
            menu.add_command(label=key.replace('_', ' ').title() + '…', command=lambda k=key: self._choose_color(k))
        for key, maximum in (('corner_radius', 200), ('border_thickness', 20)):
            menu.add_command(label=key.replace('_', ' ').title() + '…', command=lambda k=key, m=maximum: self._ask_number(k, m))
        menu.add_command(label='Widget opacity…', command=self._ask_opacity)
        menu.add_command(label='Toggle always on top', command=lambda: self.set_topmost(not self._settings['topmost']))
        menu.add_command(label='Lock / unlock position', command=lambda: self.set_locked(not self._settings['locked']))
        menu.add_command(label='Hide desktop artwork', command=self._on_hide)
        return menu

    def _popup(self, event):
        try:
            self._menu.tk_popup(event.x_root, event.y_root)
        finally:
            self._menu.grab_release()
        return 'break'

    def _start_drag(self, event):
        if not self._settings['locked']:
            self._drag_origin = (event.x_root, event.y_root, self.winfo_x(), self.winfo_y())

    def _drag(self, event):
        if self._drag_origin and not self._settings['locked']:
            x, y, left, top = self._drag_origin
            self.geometry(f'+{left + event.x_root - x}+{top + event.y_root - y}')

    def _start_resize(self, event):
        if not self._settings['locked']:
            self._resize_origin = (event.x_root, event.y_root, self.winfo_width(), self.winfo_height())

    def _resize(self, event):
        if self._resize_origin and not self._settings['locked']:
            x, y, width, height = self._resize_origin
            width = max(self.MIN_SIZE, min(self.MAX_SIZE, width + event.x_root - x))
            height = max(self.MIN_SIZE, min(self.MAX_SIZE, height + event.y_root - y))
            self.geometry(f'{width}x{height}')

    def _end_interaction(self, event):
        self._drag_origin = self._resize_origin = None
        self._schedule_save()

    def _configure_changed(self, event):
        if event.widget is self and self._placed and not self._closed and self.state() != 'withdrawn':
            self._schedule_save()
            self._schedule_render()

    def _schedule_save(self):
        if self._save_job:
            self.after_cancel(self._save_job)
        self._save_job = self.after(350, self._persist_geometry)

    def _apply_placement(self, rect, monitor):
        self._drag_origin = self._resize_origin = None
        rect = clamp_rect(rect, monitor)
        self.geometry(f'{rect.width}x{rect.height}+{rect.x}+{rect.y}')
        self.update_idletasks()
        self._persist_geometry()
        self._schedule_render()

    def set_size_preset(self, name):
        if self._closed or not isinstance(name, str) or name not in SIZE_PRESETS:
            return
        rect = Rect(self.winfo_x(), self.winfo_y(), self.winfo_width(), self.winfo_height())
        monitor = monitor_for_rect(rect, self._monitors())
        scale = window_dpi_scale(self.winfo_id(), fallback_dpi=self.winfo_fpixels('1i'))
        side = min(self.MAX_SIZE, monitor.width, monitor.height,
                   max(self.MIN_SIZE, round(SIZE_PRESETS[name] * scale)))
        self._apply_placement(Rect(rect.x, rect.y, side, side), monitor)

    def reset_placement(self):
        if self._closed:
            return
        self.update_idletasks()
        rect = Rect(self.winfo_x(), self.winfo_y(), self.winfo_width(), self.winfo_height())
        monitors = self._monitors()
        rect = Rect(rect.x, rect.y, min(self.MAX_SIZE, max(self.MIN_SIZE, rect.width)),
                    min(self.MAX_SIZE, max(self.MIN_SIZE, rect.height)))
        centered = center_rect(rect, self.manager.get_settings(self.widget_id)['placement'], monitors)
        self._apply_placement(centered, monitor_for_rect(centered, monitors))

    def _persist_geometry(self):
        if self._save_job:
            self.after_cancel(self._save_job)
        self._save_job = None
        if self._closed or not self._placed:
            return
        rect = Rect(self.winfo_x(), self.winfo_y(), self.winfo_width(), self.winfo_height())
        monitor = monitor_for_rect(rect, self._monitors())
        rect = Rect(rect.x, rect.y, min(rect.width, monitor.width), min(rect.height, monitor.height))
        rect = clamp_rect(rect, monitor)
        self.geometry(f'{rect.width}x{rect.height}+{rect.x}+{rect.y}')
        self.manager.update_settings(self.widget_id, {'placement': save_layout(rect, monitor, scale=self._settings['scale'])})

    def show(self):
        if self._closed:
            return
        if self.state() != 'withdrawn':
            self.lift()
            return
        placement = self.manager.get_settings(self.widget_id)['placement']
        width = max(self.MIN_SIZE, min(self.MAX_SIZE, placement['width'] or 300))
        height = max(self.MIN_SIZE, min(self.MAX_SIZE, placement['height'] or 300))
        monitors = self._monitors()
        monitor = next((m for m in monitors if m.name == placement['monitor']), next((m for m in monitors if m.is_primary), monitors[0]))
        rect = restore_rect(placement, monitors, width=min(width, monitor.width), height=min(height, monitor.height))
        self.geometry(f'{rect.width}x{rect.height}+{rect.x}+{rect.y}')
        self._placed = True
        self.deiconify()
        self._apply_appearance()
        self._on_state(self.controller.snapshot())

    def hide(self):
        if self._closed:
            return
        self._persist_geometry()
        for name in ('_save_job', '_render_job'):
            job = getattr(self, name)
            if job:
                self.after_cancel(job)
                setattr(self, name, None)
        self._cancel_request()
        self._identity = self._source = self._photo = None
        self.canvas.delete('all')
        self.withdraw()

    def close(self):
        if self._closed:
            return
        self.hide()
        self._closed = True
        self._unsubscribe_state()
        self.destroy()
