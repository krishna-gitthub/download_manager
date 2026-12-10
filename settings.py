"""
settings.py – Manages user preferences (download directory, user-agent, etc.)
"""
import os
import json
from pathlib import Path, PureWindowsPath
from app_paths import user_file

class SettingsManager:
    def __init__(self, settings_file=None):
        self.settings_file = settings_file or user_file("idm_clone_settings.json")
        
        # Default values
        self.default_download_dir = os.path.join(os.path.expanduser("~"), "Downloads")
        self.user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36"
        self.max_concurrent_downloads = 4
        self.minimize_to_tray = False
        self.prompt_for_copied_links = False
        
        self.load()

    def load(self):
        if not os.path.exists(self.settings_file):
            # Import an installation-local settings file once. Never follow the launch directory.
            legacy = Path(__file__).with_name("idm_clone_settings.json")
            if legacy.is_file() and Path(self.settings_file) == user_file("idm_clone_settings.json"):
                self._read(legacy)
                directory = PureWindowsPath(self.default_download_dir)
                if directory.parts[-2:] == ("Downloads", "test_workspace") and not Path(directory.as_posix()).is_dir():
                    self.default_download_dir = os.path.expanduser("~/Downloads")
            self.save() # Create settings file with defaults if it doesn't exist
            return
            
        self._read(self.settings_file)

    def _read(self, path):
        try:
            with open(path, "r") as f:
                settings_data = json.load(f)
                self.default_download_dir = settings_data.get("default_download_dir", self.default_download_dir)
                self.minimize_to_tray = settings_data.get("minimize_to_tray") is True
                self.prompt_for_copied_links = settings_data.get("prompt_for_copied_links") is True
                self.user_agent = settings_data.get("user_agent", self.user_agent)
                self.max_concurrent_downloads = settings_data.get("max_concurrent_downloads", self.max_concurrent_downloads)
        except (IOError, json.JSONDecodeError) as e:
            print(f"Warning: Could not load settings from {self.settings_file}. Using defaults. Error: {e}")

    def save(self):
        settings_data = {
            "default_download_dir": self.default_download_dir,
            "user_agent": self.user_agent,
            "minimize_to_tray": self.minimize_to_tray,
            "prompt_for_copied_links": self.prompt_for_copied_links,
            "max_concurrent_downloads": self.max_concurrent_downloads
        }
        try:
            with open(self.settings_file, "w") as f:
                json.dump(settings_data, f, indent=4)
        except IOError as e:
            print(f"Error: Could not save settings to {self.settings_file}. Error: {e}")
