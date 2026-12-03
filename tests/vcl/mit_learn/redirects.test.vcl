// Host and path redirects. path_redirects is PATH_REDIRECTS in vcl.py, so
// entries named here must stay in it.

// @scope: recv
// @suite: the legacy domain raises the redirect-host error
sub test_legacy_domain_redirects {
  set req.http.host = "mitopen-rc.odl.mit.edu";
  set req.url = "/search?q=ai";
  testing.call_subroutine("vcl_recv");
  assert.error(618, "redirect-host");
}

// @scope: error
// @suite: redirect-host is a 302 to the frontend domain with the path and query
sub test_redirect_host_target {
  set req.url = "/search?q=ai";
  set obj.status = 618;
  set obj.response = "redirect-host";
  testing.call_subroutine("vcl_error");
  assert.equal(obj.status, 302);
  assert.equal(obj.http.Location, "https://rc.learn.mit.edu/search?q=ai");
}

// @scope: error
// @suite: no query string means no trailing "?"
sub test_redirect_host_without_query {
  set req.url = "/search";
  set obj.status = 618;
  set obj.response = "redirect-host";
  testing.call_subroutine("vcl_error");
  assert.equal(obj.http.Location, "https://rc.learn.mit.edu/search");
}

// @scope: recv
// @suite: the current domain is not redirected
sub test_current_domain_not_redirected {
  set req.http.host = "rc.learn.mit.edu";
  set req.url = "/search";
  testing.call_subroutine("vcl_recv");
  assert.not_error();
}

// @scope: recv
// @suite: an exact path in path_redirects raises a 601 to its target
sub test_path_redirect {
  set req.http.host = "rc.learn.mit.edu";
  set req.url = "/universal-learning/ai";
  testing.call_subroutine("vcl_recv");
  assert.error(601);
  assert.equal(req.http.redirect_dest, "/organizational-learning");
}

// @scope: recv
// @suite: a path redirect keeps the query string
sub test_path_redirect_keeps_query {
  set req.http.host = "rc.learn.mit.edu";
  set req.url = "/universal-learning/ai?utm_source=x";
  testing.call_subroutine("vcl_recv");
  assert.error(601);
  assert.equal(req.http.redirect_dest, "/organizational-learning?utm_source=x");
}

// @scope: recv
// @suite: path redirects match the whole path, not a prefix
sub test_path_redirect_is_exact {
  set req.http.host = "rc.learn.mit.edu";
  set req.url = "/universal-learning/ai/more";
  testing.call_subroutine("vcl_recv");
  assert.not_error();
}

// @scope: error
// @suite: 601 is a 301 on the same host, with a week's max-age
sub test_path_redirect_response {
  set req.http.host = "rc.learn.mit.edu";
  set req.http.redirect_dest = "/organizational-learning";
  set obj.status = 601;
  testing.call_subroutine("vcl_error");
  assert.equal(obj.status, 301);
  assert.equal(obj.http.Location, "https://rc.learn.mit.edu/organizational-learning");
  assert.equal(obj.http.Cache-Control, "max-age=604800");
}
