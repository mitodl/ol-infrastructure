// MITx Online pages that moved to MIT Learn. vcl_recv raises 602-606 with the
// target in req.http.x-redir-location; vcl_error turns each into a 301.

// @scope: recv
// @suite: a UAI B2C program goes to its MIT Learn page
sub test_uai_b2c_program {
  set req.url = "/programs/program-v1:UAI+B2C.1/";
  testing.call_subroutine("vcl_recv");
  assert.error(602);
  assert.equal(req.http.x-redir-location, "https://learn.mit.edu/courses/p/program-v1:UAI+B2C.1");
}

// @scope: recv
// @suite: UAI B2C paths match without the trailing slash too
sub test_uai_b2c_without_slash {
  set req.url = "/courses/course-v1:UAI_SOURCE+UAI.SE.1";
  testing.call_subroutine("vcl_recv");
  assert.error(602);
  assert.equal(req.http.x-redir-location, "https://learn.mit.edu/courses/course-v1:UAI_SOURCE+UAI.SE.1");
}

// @scope: recv
// @suite: a course page goes 1:1 to MIT Learn
sub test_course_page {
  set req.url = "/courses/course-v1:MITxT+18.01.1x/";
  testing.call_subroutine("vcl_recv");
  assert.error(603);
  assert.equal(req.http.x-redir-location, "https://learn.mit.edu/courses/course-v1:MITxT+18.01.1x");
}

// @scope: recv
// @suite: a course page with a query string still matches on its path
sub test_course_page_with_query {
  set req.url = "/courses/course-v1:MITxT+18.01.1x/?utm_source=x";
  testing.call_subroutine("vcl_recv");
  assert.error(603);
  assert.equal(req.http.x-redir-location, "https://learn.mit.edu/courses/course-v1:MITxT+18.01.1x");
}

// @scope: recv
// @suite: a program page goes 1:1 to MIT Learn
sub test_program_page {
  set req.url = "/programs/program-v1:MITx+DEDP";
  testing.call_subroutine("vcl_recv");
  assert.error(603);
  assert.equal(req.http.x-redir-location, "https://learn.mit.edu/programs/program-v1:MITx+DEDP");
}

// @scope: recv
// @suite: pages below a course are not redirected
sub test_course_child_page_stays {
  set req.url = "/courses/course-v1:MITxT+18.01.1x/flexible-pricing/";
  testing.call_subroutine("vcl_recv");
  assert.not_error();
}

// @scope: recv
// @suite: catalog pages go to the MITx unit page
sub test_catalog {
  set req.url = "/catalog/department/economics";
  testing.call_subroutine("vcl_recv");
  assert.error(604);
  assert.equal(req.http.x-redir-location, "https://learn.mit.edu/c/unit/mitx");
}

// @scope: recv
// @suite: the bare course and program listings go to the MITx unit page
sub test_listings {
  set req.url = "/courses/";
  testing.call_subroutine("vcl_recv");
  assert.error(604);
  assert.equal(req.http.x-redir-location, "https://learn.mit.edu/c/unit/mitx");

  set req.url = "/programs";
  testing.call_subroutine("vcl_recv");
  assert.error(604);
}

// @scope: recv
// @suite: the home page goes to the MITx unit page
sub test_home {
  set req.url = "/";
  testing.call_subroutine("vcl_recv");
  assert.error(605);
  assert.equal(req.http.x-redir-location, "https://learn.mit.edu/c/unit/mitx");
}

// @scope: recv
// @suite: a course certificate goes to the matching MIT Learn certificate
sub test_course_certificate {
  set req.url = "/certificate/1b2a6a5e-0c8e-4b9a-9f43-6f0f4f3f0d9e/";
  testing.call_subroutine("vcl_recv");
  assert.error(606);
  assert.equal(req.http.x-redir-location, "https://learn.mit.edu/certificate/course/1b2a6a5e-0c8e-4b9a-9f43-6f0f4f3f0d9e");
}

// @scope: recv
// @suite: a program certificate goes to the program certificate page
sub test_program_certificate {
  set req.url = "/certificate/program/1b2a6a5e-0c8e-4b9a-9f43-6f0f4f3f0d9e";
  testing.call_subroutine("vcl_recv");
  assert.error(606);
  assert.equal(req.http.x-redir-location, "https://learn.mit.edu/certificate/program/1b2a6a5e-0c8e-4b9a-9f43-6f0f4f3f0d9e");
}

// @scope: recv
// @suite: the app's own pages and API are not redirected
sub test_app_paths_stay {
  set req.url = "/cms/";
  testing.call_subroutine("vcl_recv");
  assert.not_error();

  set req.url = "/staff-dashboard/";
  testing.call_subroutine("vcl_recv");
  assert.not_error();

  set req.url = "/api/v2/courses/?page=2";
  testing.call_subroutine("vcl_recv");
  assert.not_error();
}

// @scope: error
// @suite: 602 appends the query with "?" when the target has none
sub test_602_query {
  set req.url = "/programs/program-v1:UAI+B2C/?utm_source=x";
  set req.http.x-redir-location = "https://learn.mit.edu/programs/program-v1:UAI+B2C";
  set obj.status = 602;
  testing.call_subroutine("vcl_error");
  assert.equal(obj.status, 301);
  assert.equal(obj.http.Location, "https://learn.mit.edu/programs/program-v1:UAI+B2C?utm_source=x");
}

// @scope: error
// @suite: 603 merges the query with "&" when the target has one, and is not stored
sub test_603_merges_query {
  set req.url = "/courses/x/?utm_source=x";
  set req.http.x-redir-location = "https://learn.mit.edu/courses/x?a=b";
  set obj.status = 603;
  testing.call_subroutine("vcl_error");
  assert.equal(obj.status, 301);
  assert.equal(obj.http.Location, "https://learn.mit.edu/courses/x?a=b&utm_source=x");
  assert.equal(obj.http.Cache-Control, "no-store");
}

// @scope: error
// @suite: 604 without a query keeps the target as-is
sub test_604_no_query {
  set req.url = "/catalog/";
  set req.http.x-redir-location = "https://learn.mit.edu/c/unit/mitx";
  set obj.status = 604;
  testing.call_subroutine("vcl_error");
  assert.equal(obj.status, 301);
  assert.equal(obj.http.Location, "https://learn.mit.edu/c/unit/mitx");
  assert.equal(obj.http.Cache-Control, "no-store");
}

// @scope: error
// @suite: 605 appends the query
sub test_605_query {
  set req.url = "/?utm_source=x";
  set req.http.x-redir-location = "https://learn.mit.edu/c/unit/mitx";
  set obj.status = 605;
  testing.call_subroutine("vcl_error");
  assert.equal(obj.status, 301);
  assert.equal(obj.http.Location, "https://learn.mit.edu/c/unit/mitx?utm_source=x");
}

// @scope: error
// @suite: 606 appends the query
sub test_606_query {
  set req.url = "/certificate/abc/?s=li";
  set req.http.x-redir-location = "https://learn.mit.edu/certificate/course/abc";
  set obj.status = 606;
  testing.call_subroutine("vcl_error");
  assert.equal(obj.status, 301);
  assert.equal(obj.http.Location, "https://learn.mit.edu/certificate/course/abc?s=li");
}

// @scope: recv
// @suite: media requests lose the /media prefix before going to the bucket
sub test_media_prefix_is_stripped {
  set req.url = "/media/course/image.png";
  set req.http.Cookie = "sessionid=abc";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.url, "/course/image.png");
  assert.is_notset(req.http.Cookie);
}
