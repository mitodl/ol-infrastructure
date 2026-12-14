// Redirects raised in vcl_recv by snippets/recv_redirects.vcl and answered in
// vcl_error by snippets/route_redirects.vcl. domain_redirects mirrors part of
// Pulumi.Production.yaml and redirects is the real ovs_redirect_dict.json, so
// entries named here must stay in them.

// @scope: recv
// @suite: a MITx Online host redirects to its learn.mit.edu host with path and query
sub test_domain_redirect_keeps_path_and_query {
  set req.http.host = "courses.mitxonline.mit.edu";
  set req.url = "/courses/course-v1:MITxT+18.01.1x+3T2024/courseware?activate_block_id=x";
  testing.call_subroutine("vcl_recv");
  assert.error(601, "https://courses.learn.mit.edu/courses/course-v1:MITxT+18.01.1x+3T2024/courseware?activate_block_id=x");
}

// @scope: recv
// @suite: no query string means no trailing "?"
sub test_domain_redirect_without_query {
  set req.http.host = "studio.mitxonline.mit.edu";
  set req.url = "/home/";
  testing.call_subroutine("vcl_recv");
  assert.error(601, "https://studio.courses.learn.mit.edu/home/");
}

// @scope: recv
// @suite: the preview host has its own target
sub test_domain_redirect_preview {
  set req.http.host = "preview.mitxonline.mit.edu";
  set req.url = "/";
  testing.call_subroutine("vcl_recv");
  assert.error(601, "https://preview.courses.learn.mit.edu/");
}

// @scope: recv
// @suite: the request path is appended to a target that has a path of its own
sub test_domain_redirect_target_with_path {
  set req.http.host = "starcellbio.mit.edu";
  set req.url = "/index.html";
  testing.call_subroutine("vcl_recv");
  assert.error(601, "https://github.com/starteam/starcellbio_html/index.html");
}

// @scope: recv
// @suite: a domain redirect wins over a path in the redirects dictionary
sub test_domain_redirect_before_dictionary {
  set req.http.host = "courses.mitxonline.mit.edu";
  set req.url = "/";
  testing.call_subroutine("vcl_recv");
  assert.error(601, "https://courses.learn.mit.edu/");
}

// @scope: recv
// @suite: certificates.mitxpro.mit.edu program credentials go to the PDF
sub test_mitxpro_program_certificate_host {
  set req.http.host = "certificates.mitxpro.mit.edu";
  set req.url = "/credentials/abc123";
  testing.call_subroutine("vcl_recv");
  assert.error(603, "https://certificates.mitxpro.mit.edu/program/abc123.pdf");
}

// @scope: recv
// @suite: mitxpro.mit.edu program credentials use the last path segment
sub test_mitxpro_program_credentials {
  set req.http.host = "mitxpro.mit.edu";
  set req.url = "/credentials/program-v1:xPRO+SysEngx/abc123";
  testing.call_subroutine("vcl_recv");
  assert.error(603, "https://certificates.mitxpro.mit.edu/program/abc123.pdf");
}

// @scope: recv
// @suite: mitxpro.mit.edu course certificates go to the course PDF
sub test_mitxpro_course_certificates {
  set req.http.host = "mitxpro.mit.edu";
  set req.url = "/certificates/abc123";
  testing.call_subroutine("vcl_recv");
  assert.error(603, "https://certificates.mitxpro.mit.edu/course/abc123.pdf");
}

// @scope: error
// @suite: 601 becomes a 301 to the redirect target
sub test_route_601 {
  set req.http.redirect_dict = "https://courses.learn.mit.edu/";
  set obj.status = 601;
  testing.call_subroutine("vcl_error");
  assert.equal(obj.status, 301);
  assert.equal(obj.http.Location, "https://courses.learn.mit.edu/");
}

// @scope: error
// @suite: a trailing-slash redirect takes precedence in the Location
sub test_route_601_slash {
  set req.http.slash_header = "/courses/6/";
  set obj.status = 601;
  testing.call_subroutine("vcl_error");
  assert.equal(obj.status, 301);
  assert.equal(obj.http.Location, "/courses/6/");
}

// @scope: error
// @suite: 603 becomes a 301 to the certificate PDF
sub test_route_603 {
  set req.http.cert_redirect = "https://certificates.mitxpro.mit.edu/course/abc123.pdf";
  set obj.status = 603;
  testing.call_subroutine("vcl_error");
  assert.equal(obj.status, 301);
  assert.equal(obj.http.Location, "https://certificates.mitxpro.mit.edu/course/abc123.pdf");
}
