// marketing_redirects: Pulumi creates the dictionary but not its items, so
// /about is the suite's fixture entry in vcl.py.

// @scope: recv
// @suite: a path in marketing_redirects raises the redirect error
sub test_marketing_redirect_raised {
  set req.url = "/about?utm_source=x";
  testing.call_subroutine("vcl_recv");
  assert.error(618, "redirect");
}

// @scope: recv
// @suite: other paths are not redirected
sub test_other_paths_not_redirected {
  set req.url = "/about/team";
  testing.call_subroutine("vcl_recv");
  assert.not_error();
}

// @scope: error
// @suite: the redirect is a 302 to the dictionary target with the query string
sub test_marketing_redirect_target {
  set req.url = "/about?utm_source=x";
  set obj.status = 618;
  set obj.response = "redirect";
  testing.call_subroutine("vcl_error");
  assert.equal(obj.status, 302);
  assert.equal(obj.http.Location, "https://mitxonline.mit.edu/about-us?utm_source=x");
}

// Not tested: a request without a query string. The handler tests
// `if (req.url.qs, ...)`, and falco treats an empty req.url.qs as true, so it
// appends a bare "?". mit_learn's handler uses std.strlen(req.url.qs) > 0,
// which does not depend on how either runtime reads an empty string.
