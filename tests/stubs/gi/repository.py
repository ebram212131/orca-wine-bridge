"""Stub gi.repository with just the GLib bits the extension uses."""


class GLib:
    @staticmethod
    def idle_add(function, *args, **kwargs):
        """Run the callback immediately and return a fake source id."""
        function(*args, **kwargs)
        return 0
