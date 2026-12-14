// /.well-known/security.txt, answered by Fastly from lib/security_txt.py.
// Every public Fastly service deploys the same two snippets; ocw_site is the
// suite falco renders, so the behaviour is checked here.

// @scope: recv
// @suite: the security.txt path is answered at the edge
sub test_security_txt_is_intercepted {
  set req.http.host = "ocw.mit.edu";
  set req.url = "/.well-known/security.txt";
  testing.inject_variable("req.is_ssl", true);
  testing.call_subroutine("vcl_recv");
  assert.error(670, "security.txt");
}

// @scope: recv
// @suite: plain HTTP is not answered (the service's force-TLS redirect handles it)
sub test_security_txt_needs_tls {
  set req.http.host = "ocw.mit.edu";
  set req.url = "/.well-known/security.txt";
  testing.inject_variable("req.is_ssl", false);
  testing.call_subroutine("vcl_recv");
  assert.not_error();
}

// @scope: recv
// @suite: other well-known paths reach the origin as before
sub test_other_well_known_paths_pass_through {
  set req.http.host = "ocw.mit.edu";
  set req.url = "/.well-known/assetlinks.json";
  testing.inject_variable("req.is_ssl", true);
  testing.call_subroutine("vcl_recv");
  assert.not_error();
}

// @scope: error
// @suite: the synthetic response is a 200 text/plain
sub test_security_txt_response {
  set obj.status = 670;
  set obj.response = "security.txt";
  testing.call_subroutine("vcl_error");
  assert.equal(obj.status, 200);
  assert.equal(obj.http.Content-Type, "text/plain; charset=utf-8");
}
