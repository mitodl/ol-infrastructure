// snippets/cache_key_query_whitelist.vcl, rendered with
// CACHE_KEY_QUERY_PARAM_WHITELIST. The service hashes on X-Cache-Key-Url and
// the host (a request setting the renderer does not reproduce), so the header
// is what decides which requests share a cached object.

// @scope: recv
// @suite: params outside the whitelist are dropped and the rest sorted
sub test_unlisted_params_are_dropped {
  set req.http.host = "rc.learn.mit.edu";
  set req.url = "/search?topic=ai&utm_source=x&q=data&fbclid=y";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.http.X-Cache-Key-Url, "/search?q=data&topic=ai");
}

// @scope: recv
// @suite: the URL sent to the origin is unchanged
sub test_origin_url_is_unchanged {
  set req.http.host = "rc.learn.mit.edu";
  set req.url = "/search?topic=ai&utm_source=x";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.url, "/search?topic=ai&utm_source=x");
}

// @scope: recv
// @suite: requests that differ only in tracking params share a key
sub test_tracking_params_share_a_key {
  set req.http.host = "rc.learn.mit.edu";
  set req.url = "/?utm_campaign=a";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.http.X-Cache-Key-Url, "/");
}

// @scope: recv
// @suite: the _rsc token's value is normalized out of the key
sub test_rsc_value_is_normalized {
  set req.http.host = "rc.learn.mit.edu";
  set req.url = "/dashboard?_rsc=1a2b3c";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.http.X-Cache-Key-Url, "/dashboard?_rsc=1");
}

// @scope: recv
// @suite: a bare _rsc still marks the key as a component request
sub test_bare_rsc_is_kept {
  set req.http.host = "rc.learn.mit.edu";
  set req.url = "/dashboard?_rsc";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.http.X-Cache-Key-Url, "/dashboard?_rsc=1");
}

// @scope: recv
// @suite: Next.js asset requests keep their whole query in the key
sub test_next_assets_are_untouched {
  set req.http.host = "rc.learn.mit.edu";
  set req.url = "/_next/image?url=%2Fimages%2Fa.png&w=640&q=75";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.http.X-Cache-Key-Url, "/_next/image?url=%2Fimages%2Fa.png&w=640&q=75");
}

// @scope: miss
// @suite: the internal key header is not sent to the origin
sub test_key_header_stripped_on_miss {
  set bereq.http.X-Cache-Key-Url = "/search";
  testing.call_subroutine("vcl_miss");
  assert.is_notset(bereq.http.X-Cache-Key-Url);
}
