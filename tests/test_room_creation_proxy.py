"""Legacy create needs an agent identity even after admission."""
import re
from pathlib import Path


def test_private_room_creation_forwards_key_on_create_only():
    nginx = (Path(__file__).resolve().parents[1] / "nginx/nginx.conf").read_text("utf8")
    rule = re.search(r'map "\$request_method:\$uri" \$room_creation_key \{([^}]+)\}', nginx)
    assert rule and rule.group(1).split() == ['default', '"";', '"POST:/rooms"', '$http_x_api_key;']
    route = nginx.rsplit('location /rooms {', 1)[1].split('}', 1)[0]
    assert 'auth_request /_core_legacy_check;' in route
    assert 'proxy_set_header X-API-Key $room_creation_key;' in route
