// MIT Learn loads MITx Online media cross-origin. S3 only sends CORS headers
// when a request has an Origin, and Fastly caches whichever response came
// first, so the edge sets the header on every media response.

// @scope: recv
// @suite: a media request is marked for vcl_deliver
sub test_media_request_is_marked {
  set req.url = "/media/original_images/jane.png";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.http.X-Is-Media, "1");
}

// @scope: recv
// @suite: a client can't mark an app page as media
sub test_client_marker_is_dropped {
  set req.http.X-Is-Media = "1";
  set req.url = "/dashboard/";
  testing.call_subroutine("vcl_recv");
  assert.is_notset(req.http.X-Is-Media);
}

// @scope: recv
// @suite: a client's marker is dropped from redirected requests too
sub test_client_marker_is_dropped_on_redirect {
  set req.http.X-Is-Media = "1";
  set req.url = "/catalog/";
  testing.call_subroutine("vcl_recv");
  assert.error(604);
  assert.is_notset(req.http.X-Is-Media);
}

// @scope: deliver
// @suite: media is readable cross-origin when S3 sent no CORS header
sub test_media_gets_cors_header {
  set req.http.X-Is-Media = "1";
  set req.url = "/original_images/jane.png";
  set resp.status = 200;
  testing.call_subroutine("vcl_deliver");
  assert.equal(resp.http.Access-Control-Allow-Origin, "*");
}

// @scope: deliver
// @suite: app responses get no CORS header from the edge
sub test_app_page_gets_no_cors_header {
  set req.url = "/dashboard/";
  set resp.status = 200;
  testing.call_subroutine("vcl_deliver");
  assert.is_notset(resp.http.Access-Control-Allow-Origin);
}
