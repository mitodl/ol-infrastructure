// Certificate signature images stay out of search results. vcl_recv strips
// /media, so vcl_deliver sees the S3 key.

// @scope: recv
// @suite: a signature request reaches S3 under signatures/
sub test_signature_url_is_the_s3_key {
  set req.url = "/media/signatures/jane.png?v=1";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.url, "/signatures/jane.png?v=1");
  assert.equal(req.http.X-Is-Media, "1");
}

// @scope: recv
// @suite: a client can't mark its own request as media
sub test_client_media_marker_is_dropped {
  set req.http.X-Is-Media = "1";
  set req.url = "/signatures/";
  testing.call_subroutine("vcl_recv");
  assert.is_notset(req.http.X-Is-Media);
}

// @scope: recv
// @suite: the marker is dropped from redirected requests too
sub test_client_media_marker_is_dropped_on_redirect {
  set req.http.X-Is-Media = "1";
  set req.url = "/catalog/";
  testing.call_subroutine("vcl_recv");
  assert.error(604);
  assert.is_notset(req.http.X-Is-Media);
}

// @scope: deliver
// @suite: signature images are marked noindex
sub test_signature_is_noindex {
  set req.http.X-Is-Media = "1";
  set req.url = "/signatures/jane.png?v=1";
  set resp.status = 200;
  testing.call_subroutine("vcl_deliver");
  assert.equal(resp.http.X-Robots-Tag, "noindex, noimageindex");
}

// @scope: deliver
// @suite: other media stays indexable
sub test_other_media_is_indexable {
  set req.http.X-Is-Media = "1";
  set req.url = "/original_images/signatures/course.png";
  set resp.status = 200;
  testing.call_subroutine("vcl_deliver");
  assert.is_notset(resp.http.X-Robots-Tag);
}

// @scope: deliver
// @suite: an app page under /signatures/ stays indexable
sub test_app_page_is_indexable {
  set req.url = "/signatures/";
  set resp.status = 200;
  testing.call_subroutine("vcl_deliver");
  assert.is_notset(resp.http.X-Robots-Tag);
}
