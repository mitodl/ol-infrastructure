// The Learn AI frontend is a static export in the S3 bucket under /frontend/.
// files/frontend_path_prefix.vcl maps site paths onto it in vcl_recv and
// files/custom_404.vcl serves its 404 page in vcl_deliver.

// @scope: recv
// @suite: the root is the frontend's index page
sub test_root_is_index {
  set req.url = "/";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.url, "/frontend/index.html");
}

// @scope: recv
// @suite: an extensionless page path gets .html and the /frontend prefix
sub test_page_gets_html_and_prefix {
  set req.url = "/chat";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.url, "/frontend/chat.html");
}

// @scope: recv
// @suite: the query string survives the rewrite
sub test_query_string_is_kept {
  set req.url = "/chat?thread=abc";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.url, "/frontend/chat.html?thread=abc");

  set req.url = "/?utm_source=x";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.url, "/frontend/index.html?utm_source=x");
}

// @scope: recv
// @suite: assets keep their path under the prefix
sub test_asset_gets_prefix {
  set req.url = "/_next/static/chunks/main-0123abcd.js";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.url, "/frontend/_next/static/chunks/main-0123abcd.js");
}

// @scope: recv
// @suite: a directory path is prefixed without .html
sub test_directory_gets_prefix_only {
  set req.url = "/about/";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.url, "/frontend/about/");
}

// With a query string, an already-prefixed path gets the query appended
// twice. That and the HEAD routing below are current behaviour, not intended:
// tracked in witan task tk-fix-learn-ai-s-fastly-frontend-vcl-duplicated-qu-8c30cf.

// @scope: recv
// @suite: an already-prefixed path without a query is not prefixed twice
sub test_prefixed_path_unchanged {
  set req.url = "/frontend/404.html";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.url, "/frontend/404.html");
}

// @scope: recv
// @suite: an already-prefixed path with a query gets the query twice (current behaviour)
sub test_prefixed_path_query_is_doubled {
  set req.url = "/frontend/404.html?x=1";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.url, "/frontend/404.html?x=1?x=1");
}

// @scope: recv
// @suite: a HEAD request gets .html but not the /frontend prefix (current behaviour)
sub test_non_get_is_not_prefixed {
  set req.method = "HEAD";
  set req.url = "/chat";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.url, "/chat.html");
}

// @scope: deliver
// @suite: a 404 restarts the request for the frontend's 404 page
sub test_404_serves_custom_page {
  set req.url = "/frontend/missing.html";
  set resp.status = 404;
  testing.call_subroutine("vcl_deliver");
  assert.restart();
  assert.equal(req.url, "/frontend/404.html");
}

// @scope: deliver
// @suite: the bucket's 403 for a missing key is treated as a 404
sub test_403_serves_custom_page {
  set req.url = "/frontend/missing.html";
  set resp.status = 403;
  testing.call_subroutine("vcl_deliver");
  assert.restart();
  assert.equal(req.url, "/frontend/404.html");
}

// @scope: deliver
// @suite: a missing 404 page is delivered rather than restarted forever
sub test_missing_404_page_does_not_loop {
  set req.url = "/frontend/404.html";
  set resp.status = 404;
  testing.call_subroutine("vcl_deliver");
  assert.not_restart();
}

// @scope: deliver
// @suite: successful responses are delivered as-is
sub test_200_is_delivered {
  set req.url = "/frontend/chat.html";
  set resp.status = 200;
  testing.call_subroutine("vcl_deliver");
  assert.not_restart();
  assert.equal(req.url, "/frontend/chat.html");
}

// @scope: error
// @suite: the redirect-host error sends a 302 to the frontend domain with path and query
sub test_redirect_host {
  set req.url = "/chat?thread=abc";
  set obj.status = 618;
  set obj.response = "redirect-host";
  testing.call_subroutine("vcl_error");
  assert.equal(obj.status, 302);
  assert.equal(obj.http.Location, "https://learn-ai.ol.mit.edu/chat?thread=abc");
}

// @scope: error
// @suite: no query string means no trailing "?"
sub test_redirect_host_without_query {
  set req.url = "/chat";
  set obj.status = 618;
  set obj.response = "redirect-host";
  testing.call_subroutine("vcl_error");
  assert.equal(obj.http.Location, "https://learn-ai.ol.mit.edu/chat");
}
