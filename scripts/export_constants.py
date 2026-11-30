"""Declarative export rules shared by fingerprinting and sanitization."""
ALLOWED_GROUPS = ("bili_23191782", "yt_wujixuanshi")


IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})


PRIVATE_KEYS = frozenset({"cookie", "cookies", "sessdata", "bili_jct", "authorization", "password", "passwd", "token", "access_token", "refresh_token", "api_key", "apikey", "secret", "username", "user_name", "server_url", "asr_server_url", "endpoint", "proxy", "video_path", "audio_path", "local_path", "download_path", "output_dir", "config_json", "params_json"})
