// OCW course routing (/courses/o -> the OCW bucket), the Image Optimizer,
// media content types, and the OCW 404 page. The backends are chosen by
// Fastly conditions on var.is_ocw_request and var.is_media_request, which the
// renderer does not reproduce, so these check the URL and headers only.
//
// Not covered, because falco 2.3.0 differs from Fastly here:
// - testing.inject_variable has no effect on req.restarts or
//   fastly.ff.visits_this_service (both read back 0), so the shield's
//   stale-while-revalidate guard and the /not-found URL restore can't run.
// - regsub does not replace an empty match, so "/?$" leaves a page URL
//   without a trailing slash as it is. Fastly appends /index.html
//   (https://learn.mit.edu/courses/o/18-01sc-single-variable-calculus-fall-2010/pages/syllabus
//   returns the page).

// @scope: recv
// @suite: /courses/o/ is rewritten to the bucket path with index.html
sub test_ocw_course_page {
  set req.http.host = "rc.learn.mit.edu";
  set req.url = "/courses/o/18-01sc-single-variable-calculus-fall-2010/";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.url, "/ocw-course-v3/courses/18-01sc-single-variable-calculus-fall-2010/index.html");
}

// @scope: recv
// @suite: the query string is dropped before the bucket fetch
sub test_ocw_course_drops_query {
  set req.http.host = "rc.learn.mit.edu";
  set req.url = "/courses/o/18-01sc-single-variable-calculus-fall-2010/?utm_source=x";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.url, "/ocw-course-v3/courses/18-01sc-single-variable-calculus-fall-2010/index.html");
}

// @scope: recv
// @suite: files keep their name
sub test_ocw_course_file {
  set req.http.host = "rc.learn.mit.edu";
  set req.url = "/courses/o/18-01sc-single-variable-calculus-fall-2010/notes.pdf";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.url, "/ocw-course-v3/courses/18-01sc-single-variable-calculus-fall-2010/notes.pdf");
}

// @scope: recv
// @suite: the original URL is kept for the 404 handler
sub test_orig_req_url_is_kept {
  set req.http.host = "rc.learn.mit.edu";
  set req.url = "/courses/o/missing/";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.http.orig-req-url, "/courses/o/missing/");
}

// @scope: recv
// @suite: OCW course images go through the Image Optimizer with their query string
sub test_ocw_image_is_optimized {
  set req.http.host = "rc.learn.mit.edu";
  set req.url = "/courses/o/18-01sc-single-variable-calculus-fall-2010/cover.jpg?width=400";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.http.X-Fastly-Imageopto-Api, "fastly");
  assert.equal(req.url, "/ocw-course-v3/courses/18-01sc-single-variable-calculus-fall-2010/cover.jpg?width=400");
}

// @scope: recv
// @suite: a client cannot opt a request into the Image Optimizer
sub test_client_imageopto_header_is_dropped {
  set req.http.host = "rc.learn.mit.edu";
  set req.http.X-Fastly-Imageopto-Api = "fastly";
  set req.url = "/courses/o/18-01sc-single-variable-calculus-fall-2010/notes.pdf?x=1";
  testing.call_subroutine("vcl_recv");
  assert.is_notset(req.http.X-Fastly-Imageopto-Api);
  assert.equal(req.url, "/ocw-course-v3/courses/18-01sc-single-variable-calculus-fall-2010/notes.pdf");
}

// @scope: recv
// @suite: images outside the OCW paths are not optimized
sub test_non_ocw_image_is_not_optimized {
  set req.http.host = "rc.learn.mit.edu";
  set req.url = "/media/cover.jpg";
  testing.call_subroutine("vcl_recv");
  assert.is_notset(req.http.X-Fastly-Imageopto-Api);
}

// @scope: recv
// @suite: cookies are dropped from every request
sub test_cookies_are_dropped {
  set req.http.host = "rc.learn.mit.edu";
  set req.http.Cookie = "sessionid=abc";
  set req.url = "/dashboard";
  testing.call_subroutine("vcl_recv");
  assert.is_notset(req.http.Cookie);
}

// @scope: fetch
// @suite: video files get a playable Content-Type
sub test_media_content_type {
  set req.url = "/media/video.mp4";
  set beresp.http.Content-Type = "binary/octet-stream";
  testing.call_subroutine("vcl_fetch");
  assert.equal(beresp.http.Content-Type, "video/mp4");
}

// @scope: deliver
// @suite: an OCW 404 restarts as a full-page request for /not-found
sub test_ocw_404_restarts_to_not_found {
  set req.http.orig-req-url = "/courses/o/missing/";
  set req.url = "/ocw-course-v3/courses/missing/index.html";
  set req.http.RSC = "1";
  set resp.status = 404;
  testing.call_subroutine("vcl_deliver");
  assert.restart();
  assert.equal(req.url, "/not-found");
  assert.is_notset(req.http.RSC);
}

// @scope: deliver
// @suite: a 404 outside /courses/o is delivered as-is
sub test_non_ocw_404_is_delivered {
  set req.http.orig-req-url = "/missing";
  set req.url = "/missing";
  set resp.status = 404;
  testing.call_subroutine("vcl_deliver");
  assert.not_restart();
}

// @scope: deliver
// @suite: optimized images without Cache-Control get a week's max-age
sub test_optimized_image_cache_control {
  set req.url = "/ocw-course-v3/courses/x/cover.jpg";
  set resp.status = 200;
  set resp.http.Fastly-Io-Info = "ifsz=1000 idim=10x10";
  testing.call_subroutine("vcl_deliver");
  assert.equal(resp.http.Cache-Control, "max-age=604800");
}

// @scope: deliver
// @suite: the Next.js noindex header is stripped
sub test_noindex_header_is_stripped {
  set req.url = "/";
  set resp.status = 200;
  set resp.http.X-Robots-Tag = "noindex";
  testing.call_subroutine("vcl_deliver");
  assert.is_notset(resp.http.X-Robots-Tag);
}
