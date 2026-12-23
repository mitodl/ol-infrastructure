// MFE and Site Project routing, the Studio asset TTL, and the MFE 404
// fallback, for the MITx Online QA service. The backend is chosen by the "MFE
// Path" condition, which the renderer does not reproduce, so these check the
// URL and headers the snippets leave for it.

// @scope: recv
// @suite: a legacy MFE request loses its query string and cookies for the bucket
sub test_mfe_request_is_stripped {
  set req.url = "/learn/course/course-v1:MITxT+18.01x+1T2025/home?utm_source=x";
  set req.http.Cookie = "sessionid=abc";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.url, "/learn/course/course-v1:MITxT+18.01x+1T2025/home");
  assert.is_notset(req.http.Cookie);
}

// @scope: recv
// @suite: a dubbed video request loses its query string and cookies for the bucket
sub test_dubbed_video_request_is_stripped {
  set req.url = "/media/dubbed-videos/0b6f/1/video_720p.mp4?t=10";
  set req.http.Cookie = "sessionid=abc";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.url, "/media/dubbed-videos/0b6f/1/video_720p.mp4");
  assert.is_notset(req.http.Cookie);
  assert.true(req.enable_segmented_caching);
}

// @scope: deliver
// @suite: dubbed videos are readable cross-origin, whatever S3 sent
sub test_dubbed_video_gets_cors_header {
  set req.url = "/media/dubbed-videos/0b6f/1/video_720p.mp4";
  testing.call_subroutine("vcl_deliver");
  assert.equal(resp.http.Access-Control-Allow-Origin, "*");
}

// @scope: deliver
// @suite: other paths get no CORS header from the edge
sub test_other_path_gets_no_cors_header {
  set req.url = "/media/video-images/thumb.png";
  testing.call_subroutine("vcl_deliver");
  assert.is_notset(resp.http.Access-Control-Allow-Origin);
}

// @scope: recv
// @suite: other media paths are not cached in segments
sub test_other_media_is_not_segmented {
  set req.url = "/media/video-images/thumb.png";
  testing.call_subroutine("vcl_recv");
  assert.false(req.enable_segmented_caching);
}

// @scope: recv
// @suite: LMS paths are left alone
sub test_lms_request_is_untouched {
  set req.url = "/courses/course-v1:MITxT+18.01x+1T2025/courseware?x=1";
  set req.http.Cookie = "sessionid=abc";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.url, "/courses/course-v1:MITxT+18.01x+1T2025/courseware?x=1");
  assert.equal(req.http.Cookie, "sessionid=abc");
  assert.is_notset(req.http.X-Site-Project);
}

// @scope: recv
// @suite: a client cannot claim a request is for the Site Project
sub test_client_site_project_header_is_dropped {
  set req.url = "/dashboard";
  set req.http.X-Site-Project = "1";
  testing.call_subroutine("vcl_recv");
  assert.is_notset(req.http.X-Site-Project);
}

// @scope: recv
// @suite: Site Project build files are served from the bucket without /apps
sub test_site_project_asset {
  set req.url = "/apps/mitxonline-site/assets/index-abc123.js";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.http.X-Site-Project, "1");
  assert.equal(req.url, "/mitxonline-site/assets/index-abc123.js");
}

// @scope: recv
// @suite: a Site Project app route gets the Site Project's index.html
sub test_site_project_app_route {
  set req.url = "/apps/instructor-dashboard/course-v1:MITxT+18.01x+1T2025";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.http.X-Site-Project, "1");
  assert.equal(req.url, "/mitxonline-site/index.html");
}

// @scope: recv
// @suite: a root app keeps its legacy path but gets the Site Project's index.html
sub test_site_project_root_app {
  set req.url = "/gradebook/course-v1:MITxT+18.01x+1T2025";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.http.X-Site-Project, "1");
  assert.equal(req.url, "/mitxonline-site/index.html");

  set req.url = "/admin-console";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.url, "/mitxonline-site/index.html");
}

// @scope: recv
// @suite: an app that only shares a prefix with a Site Project app is not routed there
sub test_site_project_prefix_is_exact {
  set req.url = "/apps/instructor-dashboard-old/x";
  testing.call_subroutine("vcl_recv");
  assert.is_notset(req.http.X-Site-Project);
}

// @scope: fetch
// @suite: Site Project index.html is never cached
sub test_site_project_index_is_not_cached {
  set req.url = "/mitxonline-site/index.html";
  set beresp.status = 200;
  testing.call_subroutine("vcl_fetch");
  assert.equal(beresp.ttl, 0s);
  assert.equal(beresp.http.Cache-Control, "no-cache, no-store, must-revalidate");
}

// @scope: fetch
// @suite: Studio-uploaded assets are cached for 30s without the session cookie
sub test_studio_asset_ttl {
  set req.url = "/asset-v1:MITxT+18.01x+1T2025+type@asset+block@notes.pdf";
  set beresp.status = 200;
  set beresp.http.Set-Cookie = "sessionid=abc";
  testing.call_subroutine("vcl_fetch");
  assert.equal(beresp.ttl, 30s);
  assert.is_notset(beresp.http.Set-Cookie);
}

// @scope: fetch
// @suite: a private Studio asset is passed, not cached
sub test_private_studio_asset_is_passed {
  set req.url = "/asset-v1:MITxT+18.01x+1T2025+type@asset+block@exam.pdf";
  set beresp.status = 200;
  set beresp.http.Cache-Control = "private";
  testing.call_subroutine("vcl_fetch");
  assert.state(PASS);
}

// @scope: fetch
// @suite: a missing MFE file raises the custom-response error
sub test_mfe_404_raises_error {
  set req.url = "/learn/course/x/home";
  set beresp.status = 404;
  testing.call_subroutine("vcl_fetch");
  assert.error(600, "### Custom Response");
}

// @scope: error
// @suite: the custom-response error restarts on the MFE's index.html
sub test_mfe_404_serves_index {
  set req.url = "/learn/course/x/home";
  set obj.status = 600;
  testing.call_subroutine("vcl_error");
  assert.restart();
  assert.equal(req.url, "/learn/index.html");
}
