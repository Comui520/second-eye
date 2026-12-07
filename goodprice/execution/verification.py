import hashlib
import re
from urllib.parse import urlencode

from goodprice.crawler.constants import GOOFISH_ORIGIN


class VerificationPending(RuntimeError):
    """The automated worker has no permission to start another platform read yet."""


def xianyu_account_key(cookie: str) -> str | None:
    from goodprice.crawler.mtop import parse_cookie

    account_id = parse_cookie(cookie).get("unb", "").strip()
    return hashlib.sha256(account_id.encode()).hexdigest() if account_id else None


def verification_url(incident) -> str:
    target = incident.target
    if incident.stage == "search" and target.strip():
        path, params = "/search", {"q": target}
    elif incident.stage == "detail" and re.fullmatch(r"[0-9]{1,40}", target):
        path, params = "/item", {"id": target}
    elif incident.stage == "seller" and 0 < len(target) <= 200 and target.isprintable():
        path, params = "/personal", {"userId": target}
    else:
        raise ValueError("无法识别需要重新验证的闲鱼页面")
    return f"{GOOFISH_ORIGIN}{path}?{urlencode(params)}"
