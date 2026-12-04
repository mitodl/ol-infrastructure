// Cache-Control on permanent redirects, set by lib/snippets/permanent_redirect_no_store.vcl.
// Learn, MITx Online, the redirect service, OCW and xPRO all deploy the same
// snippet; it is checked here because route_redirects.vcl makes this service a
// real source of 301s with no Cache-Control, and the suite has no other deliver
// snippet to interact with. xPRO has no falco suite of its own.
//
// The snippet's `fastly.ff.visits_this_service == 0` guard, which leaves a
// shield's response to the edge alone, has no test: falco reads the variable as
// 0 and ignores testing.inject_variable() for it, and the Fastly-FF header it
// derives from cannot be set in a test.

// @scope: deliver
// @suite: a 301 with no Cache-Control is not cached by the browser
sub test_permanent_redirect_gets_no_store {
  set resp.status = 301;
  testing.call_subroutine("vcl_deliver");
  assert.equal(resp.http.Cache-Control, "no-store");
}

// @scope: deliver
// @suite: 308 is treated the same as 301
sub test_permanent_redirect_308_gets_no_store {
  set resp.status = 308;
  testing.call_subroutine("vcl_deliver");
  assert.equal(resp.http.Cache-Control, "no-store");
}

// @scope: deliver
// @suite: a Cache-Control the backend or an earlier snippet set is kept
// (Learn's week-long dictionary redirects depend on this)
sub test_existing_cache_control_is_kept {
  set resp.status = 301;
  set resp.http.Cache-Control = "max-age=604800";
  testing.call_subroutine("vcl_deliver");
  assert.equal(resp.http.Cache-Control, "max-age=604800");
}

// @scope: deliver
// @suite: a temporary redirect is left alone -- browsers do not keep it
sub test_temporary_redirect_is_untouched {
  set resp.status = 302;
  testing.call_subroutine("vcl_deliver");
  assert.not_equal(resp.http.Cache-Control, "no-store");
}

// @scope: deliver
// @suite: an ordinary response is left alone
sub test_non_redirect_is_untouched {
  set resp.status = 200;
  testing.call_subroutine("vcl_deliver");
  assert.not_equal(resp.http.Cache-Control, "no-store");
}
