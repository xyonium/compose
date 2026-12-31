import ipaddress
import pytest

from app.security import (
    URLBlockedError,
    InvalidURLError,
    InvalidSelectorError,
    is_public_ip,
    validate_css_selector,
    validate_target_host,
    validate_url,
)


class TestIPClassification:
    @pytest.mark.parametrize(
        "addr",
        [
            "8.8.8.8",
            "1.1.1.1",
            "93.184.216.34",
            "2606:2800:220:1:248:1893:25c8:1946",
            "2001:4860:4860::8888",
        ],
    )
    def test_public_ips_allowed(self, addr: str) -> None:
        assert is_public_ip(ipaddress.ip_address(addr)) is True

    @pytest.mark.parametrize(
        "addr",
        [
            # Loopback
            "127.0.0.1",
            "127.255.255.254",
            "::1",
            # RFC1918
            "10.0.0.1",
            "172.16.0.1",
            "172.31.255.255",
            "192.168.1.1",
            # Link-local / cloud metadata
            "169.254.169.254",
            "169.254.0.1",
            "fe80::1",
            # CGNAT
            "100.64.0.1",
            "100.127.255.255",
            # Unspecified / this-network / broadcast
            "0.0.0.0",
            "0.1.2.3",
            "255.255.255.255",
            "::",
            # Documentation / benchmarking / reserved / multicast
            "192.0.0.1",
            "192.0.2.1",
            "198.18.0.1",
            "198.51.100.1",
            "203.0.113.1",
            "224.0.0.1",
            "240.0.0.1",
            "2001:db8::1",
            "ff02::1",
            # ULA
            "fc00::1",
            "fd12:3456:789a::1",
            # IPv4-mapped IPv6
            "::ffff:127.0.0.1",
            "::ffff:10.0.0.1",
            "::ffff:169.254.169.254",
            "::ffff:100.64.0.1",
            "::ffff:192.168.1.1",
            # Transition / special IPv6
            "64:ff9b::127.0.0.1",
            "64:ff9b:1::1",
            "2002:7f00:0001::1",
            "2001:0000:4136:e378:8000:63bf:3fff:fdd2",
            "100::1",
        ],
    )
    def test_non_public_ips_blocked(self, addr: str) -> None:
        assert is_public_ip(ipaddress.ip_address(addr)) is False

    def test_ipv4_mapped_public_ip_allowed(self) -> None:
        assert is_public_ip(ipaddress.ip_address("::ffff:8.8.8.8")) is True


class TestURLValidation:
    def test_valid_https_and_http_urls(self) -> None:
        u1 = validate_url("https://example.com/path?a=1")
        assert u1.scheme == "https"
        assert u1.host == "example.com"
        assert u1.port == 443

        u2 = validate_url("http://example.com:80/foo")
        assert u2.scheme == "http"
        assert u2.port == 80

    def test_custom_allowed_ports(self) -> None:
        u = validate_url("https://example.com:8443/x", allowed_ports=frozenset({80, 443, 8443}))
        assert u.port == 8443
        with pytest.raises(URLBlockedError) as exc:
            validate_url("https://example.com:8443/x")
        assert exc.value.code == "port_not_allowed"

    @pytest.mark.parametrize(
        "url",
        [
            "file:///etc/passwd",
            "chrome://settings",
            "javascript:alert(1)",
            "data:text/html,<h1>hi</h1>",
            "ftp://example.com/file",
            "gopher://example.com/",
        ],
    )
    def test_disallowed_schemes(self, url: str) -> None:
        with pytest.raises(URLBlockedError) as exc:
            validate_url(url)
        assert exc.value.code == "scheme_not_allowed"

    def test_credentials_rejected(self) -> None:
        with pytest.raises(URLBlockedError) as exc:
            validate_url("https://user:pass@example.com/")
        assert exc.value.code == "credentials_not_allowed"

        with pytest.raises(URLBlockedError) as exc:
            validate_url("https://user@example.com/")
        assert exc.value.code == "credentials_not_allowed"

    @pytest.mark.parametrize(
        "url",
        [
            "http://api/",
            "http://redis/",
            "http://localhost/",
            "http://localhost./",
            "http://service.local/",
            "http://service.local./",
            "http://db.internal/",
            "http://app.localhost/",
            "http://router.home.arpa/",
            "http://host.localdomain/",
        ],
    )
    def test_internal_and_single_label_hosts_rejected(self, url: str) -> None:
        with pytest.raises(URLBlockedError):
            validate_url(url)

    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1/",
            "http://[::1]/",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.5/",
            "http://192.168.1.1/",
            "http://100.64.0.1/",
            "http://[::ffff:127.0.0.1]/",
            # Obfuscated IP forms
            "http://2130706433/",
            "http://0x7f000001/",
            "http://0177.0.0.1/",
            "http://127.1/",
        ],
    )
    def test_private_and_obfuscated_ip_literals_rejected(self, url: str) -> None:
        with pytest.raises(URLBlockedError):
            validate_url(url)

    @pytest.mark.parametrize(
        "url",
        [
            "",
            "   ",
            "https://example.com/\r\nInjected: 1",
            "not-a-url",
            "https:///missing-host",
            "https://example.com:notaport/",
        ],
    )
    def test_malformed_urls_rejected(self, url: str) -> None:
        with pytest.raises((InvalidURLError, URLBlockedError)):
            validate_url(url)

    def test_validate_target_host(self) -> None:
        validate_target_host("example.com", 443, frozenset({80, 443}))
        with pytest.raises(URLBlockedError):
            validate_target_host("api", 80, frozenset({80, 443}))
        with pytest.raises(URLBlockedError):
            validate_target_host("example.com", 22, frozenset({80, 443}))
        with pytest.raises(URLBlockedError):
            validate_target_host("127.0.0.1", 80, frozenset({80, 443}))


class TestCSSSelectorValidation:
    @pytest.mark.parametrize(
        "sel",
        [
            "button",
            "#submit",
            ".card > a.title",
            "input[name='q']",
            "main article h2:first-child",
            "[data-testid='login']",
        ],
    )
    def test_safe_css_selectors_allowed(self, sel: str) -> None:
        assert validate_css_selector(sel) == sel

    @pytest.mark.parametrize(
        "sel",
        [
            "",
            "   ",
            "js=document.body",
            "react=MyComponent",
            "text=Submit",
            "xpath=//button",
            "css=button",
            "role=button",
            "internal:testid=foo",
            "//button",
            "div >> button",
            "button:has-text('Go')",
            "div:text('Hello')",
            "div:nth-match(a, 1)",
            "a" * 501,
        ],
    )
    def test_unsafe_or_custom_selectors_rejected(self, sel: str) -> None:
        with pytest.raises(InvalidSelectorError):
            validate_css_selector(sel)
