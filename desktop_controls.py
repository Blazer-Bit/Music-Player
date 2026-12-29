"""A GUI-thread remote interface to the application's playback controller."""
from __future__ import annotations

import math
import tkinter as tk
from tkinter import colorchooser, simpledialog

from overlay_placement import (MonitorWorkArea, Rect, clamp_rect, center_rect, monitor_for_rect,
                               monitor_work_areas, restore_rect, save_layout)
from playback_controller import PlaybackController, PlaybackSnapshot, PositionUpdate, RepeatMode
from widget_manager import WidgetManager

LAYOUTS = ('Horizontal', 'Compact', 'Vertical')
DEFAULT_APPEARANCE = {
    'layout': 'Horizontal', 'background_color': '#202020', 'background_visible': True,
    'accent_color': '#65c8ff', 'button_color': '#333333', 'icon_size': 16,
    'control_spacing': 6, 'show_progress': True, 'show_volume': True,
    'show_time': True, 'show_shuffle': False, 'show_repeat': False,
}


def _number(value, default, low, high):
    try:
        value = float(value)
        return max(low, min(high, value)) if math.isfinite(value) else default
    except (TypeError, ValueError, OverflowError):
        return default


def validate_appearance(raw, color_valid):
    source = raw if isinstance(raw, dict) else {}
    result = {**DEFAULT_APPEARANCE, **source}
    if result['layout'] not in LAYOUTS:
        result['layout'] = 'Horizontal'
    for key in ('background_color', 'accent_color', 'button_color'):
        if not isinstance(result[key], str) or not color_valid(result[key]):
            result[key] = DEFAULT_APPEARANCE[key]
    for key in ('background_visible', 'show_progress', 'show_volume', 'show_time', 'show_shuffle', 'show_repeat'):
        if not isinstance(result[key], bool):
            result[key] = DEFAULT_APPEARANCE[key]
    for key, low, high in (('icon_size', 10, 28), ('control_spacing', 0, 16)):
        result[key] = round(_number(result[key], DEFAULT_APPEARANCE[key], low, high))
    return result


def _seconds(value):
    return _number(value, 0, 0, 1e9)


def _format_time(seconds):
    seconds = int(_seconds(seconds))
    return f'{seconds // 60}:{seconds % 60:02d}'


class DesktopControls(tk.Toplevel):
    def __init__(self, root: tk.Tk, widget_id: str, manager: WidgetManager,
                 controller: PlaybackController, on_hide):
        super().__init__(root)
        self.withdraw()
        self.widget_id, self.manager, self.controller = widget_id, manager, controller
        self._on_hide = on_hide
        self._settings = manager.get_settings(widget_id)
        self.appearance = validate_appearance(self._settings['settings'], self._valid_color)
        self._closed = self._visible = self._placed = False
        self._save_job = None
        self._unsubscribe_state = self._unsubscribe_position = None
        self._seek_generation = None
        self._duration = 0.0
        self._syncing_volume = False
        self._drag_origin = self._resize_origin = None
        self._fraction = 0.0
        self.title('Desktop Controls')
        self.overrideredirect(True)
        self.protocol('WM_DELETE_WINDOW', on_hide)

        self.header = tk.Frame(self)
        self.header.pack(fill='x')
        self.drag_handle = tk.Label(self.header, text='⋮⋮  Controls', cursor='fleur', anchor='w', padx=8)
        self.drag_handle.pack(side='left', fill='x', expand=True)
        self.menu_button = tk.Button(self.header, text='⋮', relief='flat', command=self._open_menu)
        self.menu_button.pack(side='right')
        self.drag_handle.bind('<ButtonPress-1>', self._start_drag)
        self.drag_handle.bind('<B1-Motion>', self._drag)
        self.drag_handle.bind('<ButtonRelease-1>', self._end_interaction)

        self.body = tk.Frame(self)
        self.body.pack(fill='both', expand=True, padx=10, pady=(6, 16))
        self.body.columnconfigure(0, weight=1)
        self.transport = tk.Frame(self.body)
        self.previous_button = self._button(self.transport, '⏮', controller.previous)
        self.play_pause_button = self._button(self.transport, '▶', controller.toggle_pause)
        self.next_button = self._button(self.transport, '⏭', controller.next)
        self.mute_button = self._button(self.transport, '🔊', controller.toggle_mute)
        self.shuffle_button = self._button(self.transport, '⇄', self._toggle_shuffle)
        self.repeat_button = self._button(self.transport, '↻', self._cycle_repeat)
        self.buttons = (self.previous_button, self.play_pause_button, self.next_button,
                        self.mute_button, self.shuffle_button, self.repeat_button)
        self.seek_frame = tk.Frame(self.body)
        self.seek_frame.columnconfigure(0, weight=1)
        self.seek_var = tk.DoubleVar(self, value=0)
        self.time_var = tk.StringVar(self, value='0:00 / --:--')
        self.seek_slider = tk.Scale(self.seek_frame, from_=0, to=1, variable=self.seek_var,
                                   orient='horizontal', showvalue=False, resolution=.1, length=200,
                                   highlightthickness=0, borderwidth=0, sliderlength=14)
        self.seek_slider.grid(row=0, column=0, sticky='ew')
        self.time_label = tk.Label(self.seek_frame, textvariable=self.time_var, font=('Segoe UI', 9))
        self.seek_slider.bind('<ButtonPress-1>', self._seek_press)
        self.seek_slider.bind('<B1-Motion>', self._seek_motion)
        self.seek_slider.bind('<ButtonRelease-1>', self._seek_release)
        for key in ('Left', 'Right', 'Home', 'End'):
            self.seek_slider.bind(f'<{key}>', self._seek_key)

        self.volume_frame = tk.Frame(self.body)
        self.volume_frame.columnconfigure(1, weight=1)
        self.volume_label = tk.Label(self.volume_frame, text='Volume', font=('Segoe UI', 9))
        self.volume_label.grid(row=0, column=0, padx=(0, 6))
        self.volume_var = tk.DoubleVar(self, value=controller.snapshot().volume)
        self.volume_slider = tk.Scale(self.volume_frame, from_=0, to=1, variable=self.volume_var,
                                     orient='horizontal', showvalue=False, resolution=.01,
                                     command=self._volume_changed, highlightthickness=0,
                                     borderwidth=0, sliderlength=14)
        self.volume_slider.grid(row=0, column=1, sticky='ew')
        self.progress = tk.Canvas(self.body, width=1, height=3, highlightthickness=0, borderwidth=0)
        self._progress_fill = self.progress.create_rectangle(0, 0, 0, 3, width=0)
        self.progress.bind('<Configure>', lambda event: self._paint_progress())
        self.resize_grip = tk.Label(self, text='◢', cursor='size_nw_se', fg='#aaaaaa')
        self.resize_grip.bind('<ButtonPress-1>', self._start_resize)
        self.resize_grip.bind('<B1-Motion>', self._resize)
        self.resize_grip.bind('<ButtonRelease-1>', self._end_interaction)
        self._menu = self._build_menu()
        self.bind('<Button-3>', self._popup)
        self.bind('<Configure>', self._configure_changed)
        self._apply_appearance()

    @staticmethod
    def _button(parent, text, command):
        return tk.Button(parent, text=text, command=command, width=3, relief='flat', borderwidth=0)

    def _valid_color(self, value):
        try:
            self.winfo_rgb(value)
            return True
        except tk.TclError:
            return False

    def _monitors(self):
        return monitor_work_areas() or [MonitorWorkArea('PRIMARY', 0, 0,
                self.winfo_screenwidth(), self.winfo_screenheight(), True)]

    def _toggle_shuffle(self):
        self.controller.set_shuffle(not self.controller.snapshot().shuffle_enabled)

    def _cycle_repeat(self):
        self.controller.set_repeat(RepeatMode.next_mode(self.controller.snapshot().repeat_mode))

    def _on_state(self, state: PlaybackSnapshot):
        if self._closed or not self._visible:
            return
        if self._seek_generation is not None and (state.track_generation != self._seek_generation or state.status == 'stopped'):
            self._seek_generation = None
        enabled = 'normal' if state.queue else 'disabled'
        for button in (self.previous_button, self.play_pause_button, self.next_button):
            button.configure(state=enabled)
        self.play_pause_button.configure(text='⏸' if state.status == 'playing' else '▶')
        self.mute_button.configure(text='🔇' if state.is_muted or state.volume == 0 else '🔊')
        self.shuffle_button.configure(bg=self.appearance['accent_color'] if state.shuffle_enabled else self.appearance['button_color'])
        self.repeat_button.configure(text='↻1' if state.repeat_mode == RepeatMode.ONE else '↻',
                                     bg=self.appearance['accent_color'] if state.repeat_mode else self.appearance['button_color'])
        self._syncing_volume = True
        try:
            if self.volume_var.get() != state.volume:
                self.volume_var.set(state.volume)
        finally:
            self._syncing_volume = False
        self._duration = _seconds(state.duration_s)
        seekable = state.track is not None and state.status != 'stopped' and self._duration > 0
        self.seek_slider.configure(to=self._duration or 1, state='normal' if seekable else 'disabled')
        self._on_position(PositionUpdate(state.track_generation, state.position_s, state.duration_s))

    def _on_position(self, update: PositionUpdate):
        if (self._closed or not self._visible or self._seek_generation is not None
                or update.track_generation != self.controller.snapshot().track_generation):
            return
        self._show_position(update.position_s, update.duration_s)

    def _show_position(self, position, duration):
        duration, position = _seconds(duration), _seconds(position)
        if duration:
            position = min(position, duration)
        self.seek_var.set(position if duration else 0)
        text = f'{_format_time(position)} / {_format_time(duration) if duration else "--:--"}'
        if self.time_var.get() != text:
            self.time_var.set(text)
        fraction = position / duration if duration else 0.0
        if fraction != self._fraction:
            self._fraction = fraction
            self._paint_progress()

    def _paint_progress(self):
        if not self._closed:
            self.progress.coords(self._progress_fill, 0, 0,
                                 self.progress.winfo_width() * self._fraction, 3)

    def _seek_at(self, event):
        left = self.seek_slider.coords(0)[0]
        right = self.seek_slider.coords(self._duration)[0]
        return max(0, min(1, (event.x - left) / max(1, right - left))) * self._duration

    def _seek_press(self, event):
        state = self.controller.snapshot()
        if self._visible and state.track is not None and state.status != 'stopped' and self._duration > 0:
            self._seek_generation = state.track_generation
            self._show_position(self._seek_at(event), self._duration)
        return 'break'

    def _seek_motion(self, event):
        if self._seek_generation is not None and self.controller.snapshot().track_generation == self._seek_generation:
            self._show_position(self._seek_at(event), self._duration)
        return 'break'

    def _seek_release(self, event):
        generation, self._seek_generation = self._seek_generation, None
        state = self.controller.snapshot()
        if (self._visible and generation is not None and generation == state.track_generation
                and state.status != 'stopped' and self._duration > 0):
            self.controller.seek(self._seek_at(event))
        if self._visible:
            self._on_state(self.controller.snapshot())
        return 'break'

    def _seek_key(self, event):
        state = self.controller.snapshot()
        if self._visible and self._duration > 0 and state.track is not None and self._seek_generation is None:
            targets = {'Home': 0, 'End': self._duration, 'Left': state.position_s - 5, 'Right': state.position_s + 5}
            self.controller.seek(targets[event.keysym])
            self._on_state(self.controller.snapshot())
        return 'break'

    def _volume_changed(self, value):
        if self._closed or not self._visible or self._syncing_volume:
            return
        volume = _number(value, self.controller.snapshot().volume, 0, 1)
        # Native Scale commands may run after the synchronous state callback.
        if abs(volume - self.controller.snapshot().volume) > 1e-6:
            self.controller.set_volume(volume)
            # A rejected command emits failure, not state; undo the native preview.
            self._syncing_volume = True
            try:
                self.volume_var.set(self.controller.snapshot().volume)
            finally:
                self._syncing_volume = False

    def _apply_appearance(self, resize=False):
        a = self.appearance
        # Suppress the contrasting panel without transparent/click-through pixels.
        bg = a['background_color'] if a['background_visible'] else a['button_color']
        for frame in (self, self.header, self.body, self.transport, self.seek_frame, self.volume_frame):
            frame.configure(bg=bg)
        for label in (self.time_label, self.volume_label, self.resize_grip):
            label.configure(bg=bg, fg='#dddddd')
        self.drag_handle.configure(bg=a['button_color'], fg='#aaaaaa', cursor='arrow' if self._settings['locked'] else 'fleur')
        self.menu_button.configure(bg=a['button_color'], fg='#dddddd')
        for button in self.buttons:
            button.configure(font=('Segoe UI Symbol', a['icon_size']), bg=a['button_color'], fg='#ffffff',
                             activebackground=a['accent_color'], activeforeground='#ffffff', disabledforeground='#777777')
        for slider in (self.seek_slider, self.volume_slider):
            slider.configure(bg=bg, troughcolor=a['button_color'], activebackground=a['accent_color'])
        self.progress.configure(bg=a['button_color'])
        self.progress.itemconfigure(self._progress_fill, fill=a['accent_color'])
        self.attributes('-alpha', self._settings['opacity'])
        self.attributes('-topmost', self._settings['topmost'])
        if self._settings['locked']:
            self.resize_grip.place_forget()
        else:
            self.resize_grip.place(relx=1, rely=1, anchor='se')
        self._apply_layout(resize)
        if self._visible:
            self._on_state(self.controller.snapshot())

    def _apply_layout(self, resize):
        a, layout = self.appearance, self.appearance['layout']
        self._seek_generation = None
        for child in (self.transport, self.seek_frame, self.volume_frame, self.progress):
            child.grid_forget()
        for button in self.buttons:
            button.pack_forget()
        self.time_label.grid_forget()
        self.transport.grid(row=0, column=0, sticky='n' if layout == 'Vertical' else 'w')
        visible = list(self.buttons[:3])
        if layout != 'Compact':
            visible.append(self.mute_button)
            if a['show_shuffle']:
                visible.append(self.shuffle_button)
            if a['show_repeat']:
                visible.append(self.repeat_button)
        for button in visible:
            padding = (a['control_spacing'] // 2, a['control_spacing'] - a['control_spacing'] // 2)
            button.pack(side='top' if layout == 'Vertical' else 'left',
                        padx=padding, pady=padding)
        if layout == 'Horizontal':
            if a['show_progress'] or a['show_time']:
                self.seek_frame.grid(row=1, column=0, sticky='ew')
            if a['show_progress']:
                self.seek_slider.grid(row=0, column=0, sticky='ew')
            else:
                self.seek_slider.grid_remove()
            if a['show_time']:
                self.time_label.grid(row=1, column=0, sticky='e')
            if a['show_volume']:
                self.volume_frame.grid(row=2, column=0, sticky='ew')
        elif a['show_progress']:
            self.progress.grid(row=1, column=0, sticky='ew', pady=(6, 0))
        self.update_idletasks()
        self._minimum = (self.winfo_reqwidth(), self.winfo_reqheight())
        self.minsize(*self._minimum)
        if self._placed and resize:
            width = max(self._minimum[0], {'Horizontal': 460, 'Compact': 180, 'Vertical': 110}[layout])
            self.geometry(f'{width}x{self._minimum[1]}')
            self.update_idletasks()
            self._persist_geometry()

    def set_option(self, key, value):
        if self._closed:
            return
        self.appearance = validate_appearance({**self.appearance, key: value}, self._valid_color)
        self.manager.update_settings(self.widget_id, {'settings': self.appearance})
        self._apply_appearance(resize=key in ('layout', 'icon_size', 'control_spacing', 'show_progress', 'show_volume', 'show_time', 'show_shuffle', 'show_repeat'))

    def set_opacity(self, value):
        self.manager.update_settings(self.widget_id, {'opacity': value})
        self._settings['opacity'] = self.manager.get_settings(self.widget_id)['opacity']
        self.attributes('-alpha', self._settings['opacity'])

    def set_topmost(self, value):
        self._settings['topmost'] = bool(value)
        self.attributes('-topmost', bool(value))
        self.manager.update_settings(self.widget_id, {'topmost': bool(value)})

    def set_locked(self, value):
        self._settings['locked'] = bool(value)
        self._drag_origin = self._resize_origin = None
        self.manager.update_settings(self.widget_id, {'locked': bool(value)})
        self._apply_appearance()

    def _ask_number(self, key, label, low, high):
        value = simpledialog.askinteger(label, label, initialvalue=self.appearance[key], minvalue=low, maxvalue=high, parent=self)
        if value is not None:
            self.set_option(key, value)

    def _choose_color(self, key):
        color = colorchooser.askcolor(self.appearance[key], parent=self)[1]
        if color:
            self.set_option(key, color)

    def _ask_opacity(self):
        value = simpledialog.askfloat('Widget opacity', 'Opacity (60–100%)', initialvalue=100 * self._settings['opacity'], minvalue=60, maxvalue=100, parent=self)
        if value is not None:
            self.set_opacity(value / 100)

    def _ask_volume(self):
        value = simpledialog.askfloat('Volume', 'Volume (0–100%)', initialvalue=100 * self.controller.snapshot().volume, minvalue=0, maxvalue=100, parent=self)
        if value is not None:
            self.controller.set_volume(value / 100)

    def _build_menu(self):
        menu = tk.Menu(self, tearoff=False)
        layouts = tk.Menu(menu, tearoff=False)
        for layout in LAYOUTS:
            layouts.add_command(label=layout, command=lambda selected=layout: self.set_option('layout', selected))
        menu.add_cascade(label='Layout', menu=layouts)
        for key in ('background_visible', 'show_progress', 'show_volume', 'show_time', 'show_shuffle', 'show_repeat'):
            menu.add_command(label='Toggle ' + key.replace('_', ' '), command=lambda selected=key: self.set_option(selected, not self.appearance[selected]))
        for key in ('background_color', 'accent_color', 'button_color'):
            menu.add_command(label=key.replace('_', ' ').title() + '…', command=lambda selected=key: self._choose_color(selected))
        menu.add_command(label='Icon size…', command=lambda: self._ask_number('icon_size', 'Icon size', 10, 28))
        menu.add_command(label='Control spacing…', command=lambda: self._ask_number('control_spacing', 'Control spacing', 0, 16))
        menu.add_command(label='Widget opacity…', command=self._ask_opacity)
        menu.add_command(label='Toggle always on top', command=lambda: self.set_topmost(not self._settings['topmost']))
        menu.add_command(label='Lock / unlock position', command=lambda: self.set_locked(not self._settings['locked']))
        menu.add_command(label='Reset Placement', command=self.reset_placement)
        menu.add_separator()
        menu.add_command(label='Mute / unmute', command=self.controller.toggle_mute)
        menu.add_command(label='Volume…', command=self._ask_volume)
        menu.add_command(label='Stop playback', command=self.controller.stop)
        menu.add_command(label='Hide desktop controls', command=self._on_hide)
        return menu

    def _popup(self, event):
        self._popup_at(event.x_root, event.y_root)
        return 'break'

    def _popup_at(self, x, y):
        try:
            self._menu.tk_popup(x, y)
        finally:
            self._menu.grab_release()

    def _open_menu(self):
        self._popup_at(self.menu_button.winfo_rootx(),
                       self.menu_button.winfo_rooty() + self.menu_button.winfo_height())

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
            self.geometry(f'{max(self._minimum[0], min(1600, width + event.x_root - x))}x{max(self._minimum[1], min(1000, height + event.y_root - y))}')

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
        rect = clamp_rect(Rect(rect.x, rect.y, min(rect.width, monitor.width), min(rect.height, monitor.height)), monitor)
        self.geometry(f'{rect.width}x{rect.height}+{rect.x}+{rect.y}')
        self.manager.update_settings(self.widget_id, {'placement': save_layout(rect, monitor, scale=self._settings['scale'])})

    def reset_placement(self):
        if self._closed:
            return
        self.update_idletasks()
        monitors = self._monitors()
        rect = Rect(self.winfo_x(), self.winfo_y(), self.winfo_width(), self.winfo_height())
        rect = center_rect(rect, self.manager.get_settings(self.widget_id)['placement'], monitors)
        self.geometry(f'{rect.width}x{rect.height}+{rect.x}+{rect.y}')
        self.update_idletasks()
        self._persist_geometry()

    def show(self):
        if self._closed:
            return
        if self._visible:
            self.lift()
            return
        placement = self.manager.get_settings(self.widget_id)['placement']
        monitors = self._monitors()
        width = max(self._minimum[0], min(1600, placement['width'] or {'Horizontal': 460, 'Compact': 180, 'Vertical': 110}[self.appearance['layout']]))
        height = max(self._minimum[1], min(1000, placement['height'] or self._minimum[1]))
        anchor = restore_rect(placement, monitors, width=1, height=1)
        monitor = monitor_for_rect(anchor, monitors)
        rect = restore_rect(placement, monitors, width=min(width, monitor.width), height=min(height, monitor.height))
        self.geometry(f'{rect.width}x{rect.height}+{rect.x}+{rect.y}')
        self._placed = self._visible = True
        self.deiconify()
        self._unsubscribe_state = self.controller.subscribe_state(self._on_state)
        self._unsubscribe_position = self.controller.subscribe_position(self._on_position)

    def hide(self):
        if self._closed:
            return
        self._persist_geometry()
        self._visible = False
        self._seek_generation = self._drag_origin = self._resize_origin = None
        for name in ('_unsubscribe_state', '_unsubscribe_position'):
            callback = getattr(self, name)
            if callback:
                callback()
                setattr(self, name, None)
        self.withdraw()

    def close(self):
        if self._closed:
            return
        self.hide()
        self._closed = True
        self.destroy()
