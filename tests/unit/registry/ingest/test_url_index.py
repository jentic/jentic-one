"""Unit tests for the URL-index helper library."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from jentic_one.registry.core import url_index
from jentic_one.registry.core.url_index import (
    MAX_SERVER_VARIABLE_EXPANSIONS,
    URL_INDEX_FORMAT_MARKER,
    ServerVariableMatch,
    ServerVariableSpec,
    URLIndexEntry,
    build_index_entry,
    build_path_regex,
    build_server_index_entries,
    count_segments,
    expand_path_template,
    expand_server_variables,
    extract_param_names,
    normalise_host,
    normalize_path,
    normalize_path_template,
    path_param_group_names,
    resolve_server_variable_groups,
    server_variable_specs,
    structural_regex,
)


def test_build_index_entry_absolute_url_with_port() -> None:
    entry = build_index_entry("api.example.com:8080", "/v1/users/{userId}", "https")
    assert entry.host_pattern == "api.example.com:8080"
    assert entry.host_regex.match("api.example.com:8080")
    assert entry.path_regex.match("/v1/users/abc-123")
    assert entry.segment_count == 3
    assert entry.param_names == ["userId"]


def test_build_index_entry_relative_path_server() -> None:
    entry = build_index_entry("localhost", "/api/v2/items/{itemId}", "http")
    assert entry.host_pattern == "localhost"
    assert entry.path_regex.match("/api/v2/items/42")
    assert not entry.path_regex.match("/api/v2/items/42/extra")


def test_build_index_entry_variable_host_server() -> None:
    entry = build_index_entry("{tenant}.api.example.com", "/data", "https")
    assert entry.host_regex.fullmatch("{tenant}.api.example.com")
    assert not entry.host_regex.fullmatch("acme.api.example.com")
    assert not entry.host_regex.fullmatch("foo.api.example.com")
    assert not entry.host_regex.fullmatch("api.example.com")


@pytest.mark.parametrize(
    ("server_url", "attacker_host", "template_host", "request_path"),
    [
        ("https://{tenant}/api", "attacker.example", "{tenant}", "/api/users"),
        (
            "https://api.vendor.{tld}/v1",
            "api.vendor.com.attacker.example",
            "api.vendor.{tld}",
            "/v1/users",
        ),
        (
            "https://{tenant}.example.com",
            "acme.example.com",
            "{tenant}.example.com",
            "/users",
        ),
    ],
)
def test_undeclared_host_placeholder_is_template_only(
    server_url: str, attacker_host: str, template_host: str, request_path: str
) -> None:
    expansion = build_server_index_entries(server_url, {}, "/users")

    assert not [entry for entry in expansion.entries if _match(entry, attacker_host, request_path)]
    assert any(_match(entry, template_host, request_path) for entry in expansion.entries)


def test_declared_scheme_relative_host_variable_is_template_only() -> None:
    expansion = build_server_index_entries("//{tenant}.example.com/api", {"tenant": {}}, "/users")

    assert expansion.entries
    for entry in expansion.entries:
        assert "[^/]+" not in entry.host_regex.pattern
        assert "[^:/]+" not in entry.host_regex.pattern
        assert "tenant" not in entry.param_names
    assert not [
        entry for entry in expansion.entries if _match(entry, "attacker.example.com", "/api/users")
    ]
    assert any(_match(entry, "{tenant}.example.com", "/api/users") for entry in expansion.entries)


@pytest.mark.parametrize(
    ("variables", "expected_hosts"),
    [
        ({"tenant": {"default": "demo"}}, {"demo.example.com": "demo"}),
        (
            {"tenant": {"default": "us", "enum": ["us", "eu"]}},
            {"us.example.com": "us", "eu.example.com": "eu"},
        ),
    ],
)
def test_scheme_relative_declared_host_values_resolve_directly(
    variables: dict[str, dict[str, object]], expected_hosts: dict[str, str]
) -> None:
    expansion = build_server_index_entries("//{tenant}.example.com/api", variables, "/users")

    for host, value in expected_hosts.items():
        matches = [
            match
            for entry in expansion.entries
            if (match := _match(entry, host, "/api/users")) is not None
        ]
        assert any(match.values == {"tenant": value} for match in matches)


def test_port_variable_fallback_never_frees_host() -> None:
    variables = {"host": {}, "port": {"default": "8443"}}
    expansion = build_server_index_entries("https://{host}:{port}/api", variables, "/users")

    assert not [
        entry for entry in expansion.entries if _match(entry, "attacker.example:8443", "/api/users")
    ]
    assert any(_match(entry, "{host}:8443", "/api/users") for entry in expansion.entries)


def test_no_index_entry_contains_free_host_class() -> None:
    server_shapes = [
        ("https://api.example.com/v1", {}),
        (
            "https://{region}.example.com",
            {"region": {"default": "us", "enum": ["us", "eu"]}},
        ),
        ("https://{tenant}.example.com", {"tenant": {"default": "demo"}}),
        ("https://{tenant}/api", {}),
        ("https://api.vendor.{tld}/v1", {}),
        (
            "https://{host}:{port}/api",
            {"host": {}, "port": {"default": "8443"}},
        ),
        (
            "https://{region}.example.com:{port}",
            {"region": {"default": "us", "enum": ["us", "eu"]}, "port": {"default": "8443"}},
        ),
        ("//{tenant}.example.com/api", {}),
        ("https://api.example.com/{version}", {"version": {"default": "v1"}}),
        (
            "https://{a}-{b}-{c}-{d}.example.com",
            {name: {"default": "one", "enum": ["one", "two"]} for name in ("a", "b", "c", "d")},
        ),
    ]

    for server_url, variables in server_shapes:
        expansion = build_server_index_entries(server_url, variables, "/users/{id}")
        assert expansion.entries
        for entry in expansion.entries:
            assert not url_index.is_free_host_regex(entry.host_regex.pattern), (
                server_url,
                entry.host_regex.pattern,
            )


def test_structural_regex_different_param_names_same_structure() -> None:
    regex1 = structural_regex("/users/{userId}/posts/{postId}")
    regex2 = structural_regex("/users/{id}/posts/{pid}")
    assert regex1 == regex2


def test_structural_regex_different_structures_differ() -> None:
    regex1 = structural_regex("/users/{userId}")
    regex2 = structural_regex("/users/{userId}/posts")
    assert regex1 != regex2


def test_count_segments_simple_path() -> None:
    assert count_segments("/api/v1/users") == 3


def test_count_segments_root_path() -> None:
    assert count_segments("/") == 0


def test_count_segments_parameterized_path() -> None:
    assert count_segments("/users/{userId}/posts") == 3


def test_count_segments_catch_all_returns_negative_one() -> None:
    assert count_segments("/files/{+path}") == -1


def test_count_segments_double_star_returns_negative_one() -> None:
    assert count_segments("/files/**") == -1


def test_normalise_host_strips_default_https_port() -> None:
    assert normalise_host("example.com:443", "https") == "example.com"


def test_normalise_host_strips_default_http_port() -> None:
    assert normalise_host("example.com:80", "http") == "example.com"


def test_normalise_host_preserves_non_default_port() -> None:
    assert normalise_host("example.com:8080", "https") == "example.com:8080"


def test_normalise_host_lowercases() -> None:
    assert normalise_host("API.Example.COM", "https") == "api.example.com"


def test_normalize_path_percent_encoding() -> None:
    assert normalize_path("/foo%20bar") == "/foo bar"


def test_normalize_path_dot_segment_resolution() -> None:
    assert normalize_path("/a/b/../c") == "/a/c"


def test_normalize_path_double_dot_at_start() -> None:
    assert normalize_path("/../a") == "/a"


def test_normalize_path_trailing_slash_stripped() -> None:
    assert normalize_path("/api/v1/") == "/api/v1"


def test_normalize_path_root_preserved() -> None:
    assert normalize_path("/") == "/"


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        # Trailing slash stripped, matching normalize_path on the request side (#1085).
        ("/api/bootstrap-static/", "/api/bootstrap-static"),
        ("/api/v1/", "/api/v1"),
        # Slashes adjacent to parameter tokens are preserved.
        ("/pets/{petId}", "/pets/{petId}"),
        ("/users/{id}/", "/users/{id}"),
        ("/users/{id}/posts/{postId}/", "/users/{id}/posts/{postId}"),
        # RFC 6570 operator tokens survive verbatim.
        ("/files/{+path}", "/files/{+path}"),
        ("/files/{+path}/", "/files/{+path}"),
        # Root is preserved, never emptied.
        ("/", "/"),
        # Literal normalization (percent-encoding, dot segments) still applies.
        ("/foo%20bar/{id}", "/foo bar/{id}"),
        ("/a/b/../c/{id}/", "/a/c/{id}"),
        # Already-canonical templates pass through unchanged.
        ("/v1/pets", "/v1/pets"),
    ],
)
def test_normalize_path_template(template: str, expected: str) -> None:
    assert normalize_path_template(template) == expected


@pytest.mark.parametrize("template", ["/api/thing", "/api/thing/"])
@pytest.mark.parametrize("request_path", ["/api/thing", "/api/thing/"])
def test_index_entry_matches_all_trailing_slash_combinations(
    template: str, request_path: str
) -> None:
    """The 4-quadrant matrix from #1085: template and request, each with and
    without a trailing slash, must all resolve to a match."""
    entry = build_index_entry("api.example.com", template, "https")
    assert entry.path_regex.fullmatch(normalize_path(request_path))


@pytest.mark.parametrize("template", ["/v1/pets/{petId}", "/v1/pets/{petId}/"])
@pytest.mark.parametrize("request_path", ["/v1/pets/123", "/v1/pets/123/"])
def test_index_entry_matches_parameterized_trailing_slash_combinations(
    template: str, request_path: str
) -> None:
    entry = build_index_entry("api.example.com", template, "https")
    match = entry.path_regex.fullmatch(normalize_path(request_path))
    assert match
    assert match.groupdict() == {"petId": "123"}


def test_build_index_entry_trailing_slash_template_regression() -> None:
    """The exact #1085 repro: a Fantasy Premier League trailing-slash path.

    Before the fix the stored regex kept the trailing slash while the request
    path lost it at lookup time, so the two could never agree.
    """
    entry = build_index_entry("fantasy.premierleague.com", "/api/bootstrap-static/", "https")
    assert entry.path_pattern == "/api/bootstrap-static"
    assert entry.path_regex.pattern == URL_INDEX_FORMAT_MARKER + r"^/api/bootstrap\-static$"
    assert entry.path_regex.fullmatch(normalize_path("/api/bootstrap-static/"))
    assert entry.segment_count == count_segments(normalize_path("/api/bootstrap-static/"))


def test_build_index_entry_stores_canonical_template() -> None:
    """Every derived field comes from the canonical template, keeping the
    stored pattern, regex, params, and segment count internally consistent."""
    entry = build_index_entry("api.example.com", "/users/{id}/", "https")
    assert entry.path_pattern == "/users/{id}"
    assert entry.param_names == ["id"]
    assert entry.segment_count == 2


def test_build_index_entry_root_path() -> None:
    entry = build_index_entry("api.example.com", "/", "https")
    assert entry.path_pattern == "/"
    assert entry.segment_count == 0
    assert entry.path_regex.fullmatch(normalize_path("/"))


def test_structural_regex_agrees_for_trailing_slash_variants() -> None:
    """Dedup in BuildURLIndexStage keys on the canonical template, so `/a/`
    and `/a` must collapse to one structural form."""
    assert structural_regex(normalize_path_template("/v1/pets/{id}/")) == structural_regex(
        normalize_path_template("/v1/pets/{id}")
    )


def test_expand_server_variables_none_default_preserves_placeholder() -> None:
    variables = [SimpleNamespace(name="env", default_value=None)]
    result = expand_server_variables("https://{env}.api.example.com", variables)
    assert result == "https://{env}.api.example.com"


def test_expand_server_variables_with_default_replaces() -> None:
    variables = [SimpleNamespace(name="env", default_value="prod")]
    result = expand_server_variables("https://{env}.api.example.com", variables)
    assert result == "https://prod.api.example.com"


def test_build_path_regex_catch_all_matches_multi_segment() -> None:
    pattern = build_path_regex("/files/{+path}")
    assert pattern.match("/files/a/b/c")
    assert pattern.match("/files/single")
    assert not pattern.match("/files/")


def test_build_path_regex_normal_param_does_not_match_slash() -> None:
    pattern = build_path_regex("/files/{path}")
    assert pattern.match("/files/single")
    assert not pattern.match("/files/a/b/c")


def test_structural_regex_catch_all_differs_from_normal() -> None:
    catch_all = structural_regex("/x/{+y}")
    normal = structural_regex("/x/{y}")
    assert catch_all != normal


def test_extract_param_names_strips_reserved_expansion_operator() -> None:
    # RFC 6570 reserved-expansion path templates (Google APIs) declare a `property`
    # parameter but template the token as `{+property}`. The extracted name must be
    # the bare declared name so it reconciles with the OpenAPI `in: path` parameter.
    assert extract_param_names("/v1beta/{+property}:runReport") == ["property"]


def test_extract_param_names_strips_all_rfc6570_operators() -> None:
    # RFC 6570 level-2/3 operators (`+#./;?&`) are all prefixes on the expression,
    # never part of the variable name. Stripping them keeps the declared name intact.
    template = "/{+reserved}/{#frag}/{.label}/{/seg}/{;matrix}/{?form}/{&cont}"
    assert extract_param_names(template) == [
        "reserved",
        "frag",
        "label",
        "seg",
        "matrix",
        "form",
        "cont",
    ]


# ---------------------------------------------------------------------------
# build_server_index_entries — server-variable expansion
# ---------------------------------------------------------------------------

_REGION_VARS = {"region": {"default": "us", "enum": ["us", "eu"]}}


def _match(entry: URLIndexEntry, host: str, path: str) -> ServerVariableMatch | None:
    host_m = entry.host_regex.match(host)
    path_m = entry.path_regex.match(path)
    if host_m is None or path_m is None:
        return None
    return resolve_server_variable_groups(host_m.groupdict(), path_m.groupdict())


def test_enum_path_variable_indexes_every_value_and_template() -> None:
    expansion = build_server_index_entries(
        "https://api.example.com/{region}", _REGION_VARS, "/widgets"
    )
    assert not expansion.capped
    assert sorted(e.path_pattern for e in expansion.entries) == [
        "/eu/widgets",
        "/us/widgets",
        "/{region}/widgets",
    ]
    assert all(e.host_pattern == "api.example.com" for e in expansion.entries)


@pytest.mark.parametrize(
    ("path", "values", "defaults"),
    [
        ("/us/widgets", {"region": "us"}, {}),
        ("/eu/widgets", {"region": "eu"}, {}),
        ("/{region}/widgets", {}, {"region": "us"}),
    ],
)
def test_enum_path_variable_resolves_request_values(
    path: str, values: dict[str, str], defaults: dict[str, str]
) -> None:
    expansion = build_server_index_entries(
        "https://api.example.com/{region}", _REGION_VARS, "/widgets"
    )
    matches = [m for e in expansion.entries if (m := _match(e, "api.example.com", path))]
    assert len(matches) == 1
    assert matches[0].values == values
    assert matches[0].defaults == defaults
    assert matches[0].path_params == {}


def test_enum_variable_does_not_match_undeclared_value() -> None:
    expansion = build_server_index_entries(
        "https://api.example.com/{region}", _REGION_VARS, "/widgets"
    )
    assert not [e for e in expansion.entries if _match(e, "api.example.com", "/ap/widgets")]


def test_enum_default_outside_enum_is_indexed() -> None:
    variables = {"region": {"default": "global", "enum": ["us", "eu"]}}
    expansion = build_server_index_entries("https://{region}.example.com", variables, "/x")
    assert sorted(str(e.host_pattern) for e in expansion.entries) == [
        "eu.example.com",
        "global.example.com",
        "us.example.com",
        "{region}.example.com",
    ]


def test_enum_host_variable_resolves_values_and_keeps_path_params() -> None:
    expansion = build_server_index_entries(
        "https://{region}.example.com/v1", _REGION_VARS, "/items/{itemId}"
    )
    matches = [m for e in expansion.entries if (m := _match(e, "eu.example.com", "/v1/items/42"))]
    assert len(matches) == 1
    assert matches[0].values == {"region": "eu"}
    assert matches[0].path_params == {"itemId": "42"}


@pytest.mark.parametrize(
    "server_url", ["https://{tenant}.example.com", "https://{tenant}.com", "https://{tenant}"]
)
def test_free_host_variable_indexes_default_and_template_only(server_url: str) -> None:
    variables = {"tenant": {"default": "demo"}}
    expansion = build_server_index_entries(server_url, variables, "/data")
    host = server_url.removeprefix("https://")
    # Only the declared default and the templated host route: a label the
    # caller picks never selects the API (or its credentials).
    assert sorted(e.host_pattern for e in expansion.entries) == sorted(
        [host.replace("{tenant}", "demo"), host]
    )
    other = host.replace("{tenant}", "acme")
    assert not [e for e in expansion.entries if _match(e, other, "/data")]
    templated = [m for e in expansion.entries if (m := _match(e, host, "/data"))]
    assert [(m.values, m.defaults) for m in templated] == [({}, {"tenant": "demo"})]


def test_free_path_variable_matches_any_segment() -> None:
    variables = {"version": {"default": "v1"}}
    expansion = build_server_index_entries(
        "https://api.example.com/{version}", variables, "/things"
    )
    matches = [m for e in expansion.entries if (m := _match(e, "api.example.com", "/v7/things"))]
    assert [m.values for m in matches] == [{"version": "v7"}]


def test_repeated_variable_must_agree_between_host_and_path() -> None:
    variables = {"region": {"default": "us", "enum": ["us", "eu"]}}
    expansion = build_server_index_entries("https://{region}.example.com/{region}", variables, "/w")
    assert [e for e in expansion.entries if _match(e, "eu.example.com", "/eu/w")]
    assert not [e for e in expansion.entries if _match(e, "eu.example.com", "/us/w")]


def test_path_value_comparison_is_case_sensitive() -> None:
    expansion = build_server_index_entries(
        "https://api.example.com/{region}", _REGION_VARS, "/widgets"
    )
    assert not [e for e in expansion.entries if _match(e, "api.example.com", "/EU/widgets")]


def test_empty_value_is_pinned_by_a_fixed_group() -> None:
    variables = {"prefix": {"default": "", "enum": ["", "beta"]}}
    expansion = build_server_index_entries("https://api.example.com/{prefix}", variables, "/w")
    matches = [m for e in expansion.entries if (m := _match(e, "api.example.com", "/w"))]
    assert [m.values for m in matches] == [{"prefix": ""}]


def test_port_variable_falls_back_to_defaults_and_pins_them() -> None:
    variables = {"region": {"default": "us", "enum": ["us", "eu"]}, "port": {"default": "8443"}}
    expansion = build_server_index_entries("https://{region}.example.com:{port}", variables, "/w")
    assert [e.host_pattern for e in expansion.entries] == ["us.example.com:8443"]
    match = _match(expansion.entries[0], "us.example.com:8443", "/w")
    assert match is not None
    assert match.values == {"region": "us", "port": "8443"}


def test_every_built_entry_carries_the_format_marker() -> None:
    expansion = build_server_index_entries(
        "https://api.example.com/{region}", _REGION_VARS, "/widgets"
    )
    plain = build_index_entry("api.example.com", "/widgets", "https")
    for entry in [*expansion.entries, plain]:
        assert entry.path_regex.pattern.startswith(URL_INDEX_FORMAT_MARKER)


def test_resolve_server_variable_groups_rejects_conflicting_values() -> None:
    group = "sv__" + b"region".hex()
    assert resolve_server_variable_groups({group: "us"}, {group: "eu"}) is None


def test_expansion_is_capped() -> None:
    variables = {name: {"default": "a", "enum": ["a", "b", "c", "d"]} for name in ("x", "y", "z")}
    expansion = build_server_index_entries("https://api.example.com/{x}/{y}/{z}", variables, "/o")
    assert expansion.capped
    assert sorted(e.path_pattern for e in expansion.entries) == ["/a/a/a/o", "/{x}/{y}/{z}/o"]
    assert len(expansion.entries) <= MAX_SERVER_VARIABLE_EXPANSIONS


def test_server_without_variables_yields_single_entry() -> None:
    expansion = build_server_index_entries("https://api.example.com/v1", {}, "/users/{id}")
    assert len(expansion.entries) == 1
    assert expansion.entries[0].path_pattern == "/v1/users/{id}"
    assert expansion.entries[0].param_names == ["id"]


def test_server_variable_specs_accepts_list_of_objects() -> None:
    specs = server_variable_specs(
        [SimpleNamespace(name="region", default_value="us", enum=["us", "eu", {"x": 1}])]
    )
    assert specs == [ServerVariableSpec(name="region", default="us", enum=("us", "eu"))]


def test_build_server_index_entries_digit_leading_param() -> None:
    expansion = build_server_index_entries("https://api.example.com", None, "/items/{1id}")
    assert len(expansion.entries) == 1
    entry = expansion.entries[0]
    match = entry.path_regex.fullmatch("/items/abc")
    assert match is not None
    assert match.groupdict() == {"p_1id": "abc"}
    assert expand_path_template("/items/{1id}", {"p_1id": "abc"}) == "/items/abc"


def test_build_server_index_entries_empty_catch_all_token() -> None:
    expansion = build_server_index_entries("https://api.example.com", None, "/a/{+}")
    assert len(expansion.entries) == 1
    entry = expansion.entries[0]
    match = entry.path_regex.fullmatch("/a/b/c")
    assert match is not None
    assert match.groupdict() == {"p_": "b/c"}
    assert expand_path_template("/a/{+}", {"p_": "b/c"}) == "/a/b/c"


def test_group_collision_after_prefix() -> None:
    assert path_param_group_names("/x/{1a}/{p_1a}") == {"1a": "p_1a", "p_1a": "p_1a__2"}
    expansion = build_server_index_entries("https://api.example.com", None, "/x/{1a}/{p_1a}")
    assert len(expansion.entries) == 1
    match = expansion.entries[0].path_regex.fullmatch("/x/first/second")
    assert match is not None
    assert match.groupdict() == {"p_1a": "first", "p_1a__2": "second"}
    assert (
        expand_path_template("/x/{1a}/{p_1a}", {"p_1a": "first", "p_1a__2": "second"})
        == "/x/first/second"
    )


def test_server_bindings_analyze_operation_once() -> None:
    regions = [f"r{i}" for i in range(31)]
    operation = "/users/{user-id}/{+rest}"
    with (
        patch.object(
            url_index, "normalize_path_template", wraps=normalize_path_template
        ) as normalize,
        patch.object(url_index, "path_param_group_names", wraps=path_param_group_names) as groups,
        patch.object(
            url_index, "path_param_catch_all", wraps=url_index.path_param_catch_all
        ) as catch,
    ):
        expansion = build_server_index_entries(
            "https://{region}.example.com/v1", {"region": {"enum": regions}}, operation
        )

    assert sum(call.args == (operation,) for call in normalize.call_args_list) == 1
    groups.assert_called_once()
    catch.assert_called_once()
    assert not expansion.capped
    assert [entry.host_pattern for entry in expansion.entries] == [
        f"{region}.example.com" for region in [*regions, "{region}"]
    ]
    for entry in expansion.entries:
        assert entry.param_names == ["user-id", "rest"]
        match = entry.path_regex.fullmatch("/v1/users/42/a/b")
        assert match and match.groupdict() == {"user_id": "42", "rest": "a/b"}


@pytest.mark.parametrize(
    ("template", "params", "expected", "calls"),
    [
        (
            "/{user-id}/{+rest}/{user-id}",
            {"user_id": "a%2Fb", "rest": "c/d"},
            "/a%2Fb/c/d/a%2Fb",
            0,
        ),
        ("/{id}/{missing}", {"id": "1"}, None, 0),
        ("/{user-id}/{user_id}", {"user_id": "a", "user_id__2": "b"}, "/a/b", 1),
        (
            "/{x_y__2}/{x-y}/{x_y}/{x-y}/{x_y}",
            {"x_y__2": "a", "x_y": "b", "x_y__3": "c"},
            "/a/b/c/b/c",
            1,
        ),
    ],
)
def test_expand_allocates_groups_only_on_collision(
    template: str, params: dict[str, str], expected: str | None, calls: int
) -> None:
    with patch.object(url_index, "path_param_group_names", wraps=path_param_group_names) as groups:
        assert expand_path_template(template, params) == expected
    assert groups.call_count == calls
