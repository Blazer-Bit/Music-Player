"""A fixed-size metadata view of the existing controller, on the Tk thread."""
from __future__ import annotations

import math
import tkinter as tk
from tkinter import colorchooser, font, simpledialog

from overlay_placement import (MonitorWorkArea, Rect, center_rect, clamp_rect,
                               monitor_for_rect, monitor_work_areas, restore_rect,
                               save_layout, window_dpi_scale)
from playback_controller import PlaybackController, PlaybackSnapshot
from widget_manager import WidgetManager

LAYOUTS = ('Stacked', 'Compact', 'Minimal')
DEFAULT_APPEARANCE = {
    'layout': 'Stacked', 'font_family': 'Segoe UI', 'title_size': 18,
    'artist_size': 12, 'album_size': 10, 'title_weight': 'bold',
    'title_color': '#ffffff', 'artist_color': '#dddddd', 'album_color': '#999999',
    'alignment': 'left', 'line_spacing': 5, 'background_color': '#202020',
    'background_visible': True, 'show_album': True, 'show_artist': True,
    'show_icon': False,
}


def validate_appearance(raw, color_valid):
    result = {**DEFAULT_APPEARANCE, **(raw if isinstance(raw, dict) else {})}
    for key, choices in (('layout', LAYOUTS), ('alignment', ('left', 'center', 'right')),
                         ('title_weight', ('normal', 'bold'))):
        if result[key] not in choices:
            result[key] = DEFAULT_APPEARANCE[key]
    family = result['font_family']
    if not isinstance(family, str) or not family.strip() or len(family) > 200:
        result['font_family'] = DEFAULT_APPEARANCE['font_family']
    for key in ('title_color', 'artist_color', 'album_color', 'background_color'):
        if not isinstance(result[key], str) or not color_valid(result[key]):
            result[key] = DEFAULT_APPEARANCE[key]
    for key in ('background_visible', 'show_album', 'show_artist', 'show_icon'):
        if not isinstance(result[key], bool):
            result[key] = DEFAULT_APPEARANCE[key]
    for key in ('title_size', 'artist_size', 'album_size', 'line_spacing'):
        low, high = (0, 24) if key == 'line_spacing' else (8, 48)
        try:
            value = float(result[key])
            result[key] = round(max(low, min(high, value))) if math.isfinite(value) else DEFAULT_APPEARANCE[key]
        except (ValueError, TypeError, OverflowError):
            result[key] = DEFAULT_APPEARANCE[key]
    return result


def _single_line(value):
    return ' '.join(value.split()) if isinstance(value, str) else ''


def ellipsize(text, text_font, width):
    """Measure once for normal strings; binary search only when truncating."""
    if text_font.measure(text) <= width:
        return text
    if text_font.measure('…') > width:
        return ''
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if text_font.measure(text[:middle] + '…') <= width:
            low = middle
        else:
            high = middle - 1
    return text[:low].rstrip() + '…'


class DesktopMetadata(tk.Toplevel):
    def __init__(self, root: tk.Tk, widget_id: str, manager: WidgetManager,
                 controller: PlaybackController, on_hide):
        super().__init__(root)
        self.withdraw()
        self.widget_id, self.manager, self.controller = widget_id, manager, controller
        self._on_hide = on_hide
        self._settings = manager.get_settings(widget_id)
        self.appearance = validate_appearance(self._settings['settings'], self._valid_color)
        self._closed = self._visible = self._placed = False
        self._save_job = self._render_job = self._unsubscribe_state = None
        self._drag_origin = self._resize_origin = None
        self._metadata = ('Nothing playing', '', '')
        self._source_metadata = None
        self.title('Desktop Metadata')
        self.overrideredirect(True)
        self.protocol('WM_DELETE_WINDOW', on_hide)
        self.header = tk.Frame(self)
        self.header.pack(fill='x')
        self.drag_handle = tk.Label(self.header, text='⋮⋮  Now Playing', anchor='w', padx=8)
        self.drag_handle.pack(side='left', fill='x', expand=True)
        self.menu_button = tk.Button(self.header, text='⋮', relief='flat', command=self._open_menu)
        self.menu_button.pack(side='right')
        self.drag_handle.bind('<ButtonPress-1>', self._start_drag)
        self.drag_handle.bind('<B1-Motion>', self._drag)
        self.drag_handle.bind('<ButtonRelease-1>', self._end_interaction)
        # Explicit tiny intrinsic size: text must never drive window geometry.
        self.canvas = tk.Canvas(self, width=1, height=1, highlightthickness=0, borderwidth=0)
        self.canvas.pack(fill='both', expand=True)
        self.fonts = {role: font.Font(root=self) for role in ('title', 'artist', 'album')}
        self.items = {role: self.canvas.create_text(0, 0, anchor='nw') for role in self.fonts}
        self.icon_item = self.canvas.create_text(0, 0, text='♪', anchor='nw')
        self.canvas.bind('<Configure>', self._schedule_render)
        self.resize_grip = tk.Label(self, text='◢', cursor='size_nw_se', fg='#aaaaaa')
        self.resize_grip.bind('<ButtonPress-1>', self._start_resize)
        self.resize_grip.bind('<B1-Motion>', self._resize)
        self.resize_grip.bind('<ButtonRelease-1>', self._end_interaction)
        self._menu = self._build_menu()
        self.bind('<Button-3>', self._popup)
        self.bind('<Configure>', self._configure_changed)
        self._apply_appearance()

    def _valid_color(self, value):
        try:
            self.winfo_rgb(value)
            return True
        except tk.TclError:
            return False

    def _monitors(self):
        return monitor_work_areas() or [MonitorWorkArea('PRIMARY', 0, 0,
            self.winfo_screenwidth(), self.winfo_screenheight(), True)]

    def _on_state(self, state: PlaybackSnapshot):
        if self._closed or not self._visible:
            return
        current = self.controller.snapshot()
        if state.track_generation != current.track_generation or state.track != current.track:
            return
        track = state.track
        source = (track.display_title, track.artist, track.album, track.path.stem) if track else None
        if source == self._source_metadata:
            return
        self._source_metadata = source
        metadata = ((_single_line(track.display_title) or track.path.stem,
                     _single_line(track.artist) or 'Unknown artist', _single_line(track.album))
                    if track else ('Nothing playing', '', ''))
        if metadata != self._metadata:
            self._metadata = metadata
            self._render()

    def _apply_appearance(self):
        a = self.appearance
        # Background-off removes panel styling, not native window pixels.
        bg = a['background_color'] if a['background_visible'] else '#2e2e2e'
        for surface in (self, self.header, self.canvas, self.resize_grip):
            surface.configure(bg=bg)
        self.drag_handle.configure(bg=bg, fg='#aaaaaa', cursor='arrow' if self._settings['locked'] else 'fleur')
        self.menu_button.configure(bg=bg, fg='#dddddd', activebackground=bg)
        self.attributes('-alpha', self._settings['opacity'])
        self.attributes('-topmost', self._settings['topmost'])
        if self._settings['locked']:
            self.resize_grip.place_forget()
        else:
            self.resize_grip.place(relx=1, rely=1, anchor='se')
        self._render()

    def _render(self):
        if self._closed:
            return
        if self._render_job:
            self.after_cancel(self._render_job)
            self._render_job = None
        a = self.appearance
        dpi = window_dpi_scale(self.winfo_id(), fallback_dpi=self.winfo_fpixels('1i'))
        scale = dpi * self._settings['scale']
        margin, gap = max(4, round(10 * scale)), round(a['line_spacing'] * scale)
        width, height = self.canvas.winfo_width(), self.canvas.winfo_height()
        title, artist, album = self._metadata
        rows = [('title', f'{title} — {artist}' if a['layout'] == 'Compact' and artist else title)]
        if a['layout'] != 'Compact':
            if artist and (a['layout'] == 'Stacked' or a['show_artist']):
                rows.append(('artist', artist))
            if a['layout'] == 'Stacked' and a['show_album'] and album:
                rows.append(('album', album))
        for role, text_font in self.fonts.items():
            # Pixel fonts track this window's monitor DPI, not Tk's global scaling.
            text_font.configure(family=a['font_family'], size=-max(1, round(a[role + '_size'] * 96 / 72 * scale)),
                                weight=a['title_weight'] if role == 'title' else 'normal')
            self.canvas.itemconfigure(self.items[role], text='', state='hidden',
                                      font=text_font, fill=a[role + '_color'])
        self.canvas.itemconfigure(self.icon_item, state='hidden')
        icon_width = 0
        if a['show_icon']:
            icon_width = self.fonts['artist'].measure('♪') + margin
            self.canvas.coords(self.icon_item, margin, margin)
            self.canvas.itemconfigure(self.icon_item, state='normal', font=self.fonts['artist'], fill=a['artist_color'])
        left, right = margin + icon_width, max(margin + icon_width, width - margin)
        x, anchor = {'left': (left, 'nw'), 'center': ((left + right) / 2, 'n'), 'right': (right, 'ne')}[a['alignment']]
        y = margin
        for role, text in rows:
            text_font = self.fonts[role]
            line_height = text_font.metrics('linespace')
            if y + line_height > height - margin:
                # Tiny windows prioritize a fitted title, then omit lower rows.
                if role != 'title':
                    break
                available = max(1, height - 2 * margin)
                pixel_size = abs(text_font.cget('size'))
                while pixel_size > 1 and text_font.metrics('linespace') > available:
                    pixel_size -= 1
                    text_font.configure(size=-pixel_size)
                line_height = text_font.metrics('linespace')
            self.canvas.coords(self.items[role], x, y)
            self.canvas.itemconfigure(self.items[role], text=ellipsize(text, text_font, max(0, right - left)),
                                      state='normal', anchor=anchor)
            y += line_height + gap

    def _schedule_render(self, event=None):
        if self._closed or not self._visible:
            return
        if self._render_job:
            self.after_cancel(self._render_job)
        self._render_job = self.after_idle(self._render)

    def set_option(self, key, value):
        if self._closed:
            return
        self.appearance = validate_appearance({**self.appearance, key: value}, self._valid_color)
        self.manager.update_settings(self.widget_id, {'settings': self.appearance})
        self._apply_appearance()

    def set_opacity(self, value):
        self.manager.update_settings(self.widget_id, {'opacity': value})
        self._settings['opacity'] = self.manager.get_settings(self.widget_id)['opacity']
        self.attributes('-alpha', self._settings['opacity'])

    def set_topmost(self, value):
        self._settings['topmost'] = bool(value)
        self.manager.update_settings(self.widget_id, {'topmost': bool(value)})
        self.attributes('-topmost', bool(value))

    def set_locked(self, value):
        self._settings['locked'] = bool(value)
        self._drag_origin = self._resize_origin = None
        self.manager.update_settings(self.widget_id, {'locked': bool(value)})
        self._apply_appearance()

    def _ask_number(self, key):
        low, high = (0, 24) if key == 'line_spacing' else (8, 48)
        value = simpledialog.askinteger(key.replace('_', ' ').title(), 'Value', initialvalue=self.appearance[key],
                                       minvalue=low, maxvalue=high, parent=self)
        if value is not None:
            self.set_option(key, value)

    def _ask_family(self):
        value = simpledialog.askstring('Font family', 'Installed font family', initialvalue=self.appearance['font_family'], parent=self)
        if value is not None:
            self.set_option('font_family', value)

    def _choose_color(self, key):
        value = colorchooser.askcolor(self.appearance[key], parent=self)[1]
        if value:
            self.set_option(key, value)

    def _ask_opacity(self):
        value = simpledialog.askfloat('Widget opacity', 'Opacity (60–100%)', initialvalue=100 * self._settings['opacity'],
                                     minvalue=60, maxvalue=100, parent=self)
        if value is not None:
            self.set_opacity(value / 100)

    def _build_menu(self):
        menu = tk.Menu(self, tearoff=False)
        for label, key, choices in (('Layout', 'layout', LAYOUTS), ('Alignment', 'alignment', ('left', 'center', 'right')),
                                    ('Title weight', 'title_weight', ('normal', 'bold'))):
            submenu = tk.Menu(menu, tearoff=False)
            for value in choices:
                submenu.add_command(label=value.title(), command=lambda k=key, v=value: self.set_option(k, v))
            menu.add_cascade(label=label, menu=submenu)
        menu.add_command(label='Font family…', command=self._ask_family)
        for key in ('title_size', 'artist_size', 'album_size', 'line_spacing'):
            menu.add_command(label=key.replace('_', ' ').title() + '…', command=lambda k=key: self._ask_number(k))
        for key in ('title_color', 'artist_color', 'album_color', 'background_color'):
            menu.add_command(label=key.replace('_', ' ').title() + '…', command=lambda k=key: self._choose_color(k))
        for label, key in (('Show album', 'show_album'), ('Minimal artist subtitle', 'show_artist'),
                           ('Show music icon', 'show_icon'), ('Show background', 'background_visible')):
            menu.add_command(label=label, command=lambda k=key: self.set_option(k, not self.appearance[k]))
        menu.add_separator()
        menu.add_command(label='Opacity…', command=self._ask_opacity)
        menu.add_command(label='Always on top', command=lambda: self.set_topmost(not self._settings['topmost']))
        menu.add_command(label='Lock / Unlock', command=lambda: self.set_locked(not self._settings['locked']))
        menu.add_command(label='Reset Placement', command=self.reset_placement)
        menu.add_command(label='Hide', command=self._on_hide)
        return menu

    def _popup_at(self, x, y):
        try:
            self._menu.tk_popup(x, y)
        finally:
            self._menu.grab_release()

    def _popup(self, event):
        self._popup_at(event.x_root, event.y_root)

    def _open_menu(self):
        self._popup_at(self.menu_button.winfo_rootx(), self.menu_button.winfo_rooty() + self.menu_button.winfo_height())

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
            self.geometry(f'{max(self._minimum[0], width + event.x_root - x)}x{max(self._minimum[1], height + event.y_root - y)}')

    def _end_interaction(self, event):
        self._drag_origin = self._resize_origin = None
        self._schedule_save()

    def _configure_changed(self, event):
        if event.widget is self and self._visible and self._placed and not self._closed:
            self._schedule_save()

    def _schedule_save(self):
        if self._save_job:
            self.after_cancel(self._save_job)
        self._save_job = self.after(350, self._persist_geometry)

    def _persist_geometry(self):
        if self._save_job:
            self.after_cancel(self._save_job)
        self._save_job = None
        if self._closed or not self._placed:
            return
        rect = Rect(self.winfo_x(), self.winfo_y(), self.winfo_width(), self.winfo_height())
        monitor = monitor_for_rect(rect, self._monitors())
        self.minsize(min(self._minimum[0], monitor.width), min(self._minimum[1], monitor.height))
        rect = clamp_rect(Rect(rect.x, rect.y, min(rect.width, monitor.width), min(rect.height, monitor.height)), monitor)
        self.geometry(f'{rect.width}x{rect.height}+{rect.x}+{rect.y}')
        self.manager.update_settings(self.widget_id, {'placement': save_layout(rect, monitor, scale=self._settings['scale'])})

    def reset_placement(self):
        if self._closed:
            return
        self.update_idletasks()
        rect = center_rect(Rect(self.winfo_x(), self.winfo_y(), self.winfo_width(), self.winfo_height()),
                           self.manager.get_settings(self.widget_id)['placement'], self._monitors())
        self.minsize(min(self._minimum[0], rect.width), min(self._minimum[1], rect.height))
        self.geometry(f'{rect.width}x{rect.height}+{rect.x}+{rect.y}')
        self.update_idletasks()
        self._persist_geometry()
        self._render()

    def show(self):
        if self._closed:
            return
        if self._visible:
            self.lift()
            return
        monitors = self._monitors()
        placement = self.manager.get_settings(self.widget_id)['placement']
        monitor = monitor_for_rect(restore_rect(placement, monitors, width=1, height=1), monitors)
        # GetDpiForWindow reflects the HWND's current monitor. Move first so
        # creation/previous-monitor DPI cannot enlarge saved physical geometry.
        self.minsize(1, 1)
        width, height = min(monitor.width, placement['width'] or 360), min(monitor.height, placement['height'] or 160)
        rect = restore_rect(placement, monitors, width=width, height=height)
        self.geometry(f'{rect.width}x{rect.height}+{rect.x}+{rect.y}')
        self._placed = self._visible = True
        self.deiconify()
        self.update_idletasks()
        dpi = window_dpi_scale(self.winfo_id(), fallback_dpi=self.winfo_fpixels('1i'))
        self._minimum = (round(140 * dpi), round(64 * dpi))
        self.minsize(min(self._minimum[0], monitor.width), min(self._minimum[1], monitor.height))
        width = min(monitor.width, max(self._minimum[0], placement['width'] or round(360 * dpi)))
        height = min(monitor.height, max(self._minimum[1], placement['height'] or round(160 * dpi)))
        rect = restore_rect(placement, monitors, width=width, height=height)
        self.geometry(f'{rect.width}x{rect.height}+{rect.x}+{rect.y}')
        self.update_idletasks()
        self._unsubscribe_state = self.controller.subscribe_state(self._on_state)
        self._render()

    def hide(self):
        if self._closed:
            return
        self._persist_geometry()
        self._visible = False
        self._drag_origin = self._resize_origin = None
        for name in ('_save_job', '_render_job'):
            job = getattr(self, name)
            if job:
                self.after_cancel(job)
                setattr(self, name, None)
        if self._unsubscribe_state:
            self._unsubscribe_state()
            self._unsubscribe_state = None
        self.withdraw()

    def close(self):
        if self._closed:
            return
        self.hide()
        self._closed = True
        self.destroy()
