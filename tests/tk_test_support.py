"""Test-only cleanup for repeated player roots in one GUI thread."""
import tkinter as tk


def close_player(app):
    if app is None:
        return
    if not app.shutting_down:
        # Drain ttk theme idle work while its target widgets still exist.
        app.update_idletasks()
    # Tcl owns trace commands; root.destroy() does not remove Variable traces.
    # Remove the native -> Python callback references before dropping this root.
    for value in vars(app).values():
        if isinstance(value, tk.Variable):
            for modes, command in value.trace_info():
                value.trace_remove(modes, command)
    app._on_close()
    app.scan_job_thread.join(timeout=2)
    if app.scan_job_thread.is_alive():
        raise AssertionError('Scan worker survived test cleanup')
