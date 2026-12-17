// Large OCW course files: segmented caching for zip and ova, streaming for mp4.

// @scope: recv
// @suite: a course zip under /courses/o is fetched in segments
sub test_ocw_course_zip_is_segmented {
  set req.http.host = "rc.learn.mit.edu";
  set req.url = "/courses/o/16-412j-cognitive-robotics-spring-2016/16.412j-spring-2016.zip";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.url, "/ocw-course-v3/courses/16-412j-cognitive-robotics-spring-2016/16.412j-spring-2016.zip");
  assert.true(req.enable_segmented_caching);
}

// @scope: recv
// @suite: the shield, which sees the rewritten path, also fetches in segments
sub test_ocw_course_ova_at_shield_is_segmented {
  set req.http.host = "rc.learn.mit.edu";
  set req.url = "/ocw-course-v3/courses/6-858-computer-systems-security-fall-2014/vm.OVA";
  testing.call_subroutine("vcl_recv");
  assert.true(req.enable_segmented_caching);
}

// @scope: recv
// @suite: other OCW course files are cached whole
sub test_ocw_course_pdf_is_not_segmented {
  set req.http.host = "rc.learn.mit.edu";
  set req.url = "/courses/o/18-01sc-single-variable-calculus-fall-2010/notes.pdf";
  testing.call_subroutine("vcl_recv");
  assert.false(req.enable_segmented_caching);
}

// @scope: recv
// @suite: zips outside the OCW course paths are cached whole
sub test_media_zip_is_not_segmented {
  set req.http.host = "rc.learn.mit.edu";
  set req.url = "/media/export.zip";
  testing.call_subroutine("vcl_recv");
  assert.false(req.enable_segmented_caching);
}

// @scope: recv
// @suite: the 404 page a missing course zip restarts into is cached whole
sub test_not_found_restart_is_not_segmented {
  set req.http.host = "rc.learn.mit.edu";
  set req.enable_segmented_caching = true;
  set req.url = "/not-found";
  testing.call_subroutine("vcl_recv");
  assert.false(req.enable_segmented_caching);
}

// @scope: fetch
// @suite: OCW course videos stream to the client while they are fetched
sub test_ocw_course_mp4_streams {
  set req.url = "/ocw-course-v3/courses/18-01sc-single-variable-calculus-fall-2010/lecture-1.mp4";
  testing.call_subroutine("vcl_fetch");
  assert.true(beresp.do_stream);
}

// @scope: fetch
// @suite: other OCW course files are not streamed
sub test_ocw_course_pdf_does_not_stream {
  set req.url = "/ocw-course-v3/courses/18-01sc-single-variable-calculus-fall-2010/notes.pdf";
  testing.call_subroutine("vcl_fetch");
  assert.false(beresp.do_stream);
}
