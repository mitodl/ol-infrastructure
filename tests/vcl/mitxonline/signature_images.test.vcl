// Certificate signature images stay out of search results. vcl_recv strips
// /media, so vcl_deliver sees the S3 key.

// @scope: recv
// @suite: a signature request reaches S3 under signatures/
sub test_signature_url_is_the_s3_key {
  set req.url = "/media/signatures/jane.png?v=1";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.url, "/signatures/jane.png?v=1");
}

// @scope: deliver
// @suite: signature images are marked noindex
sub test_signature_is_noindex {
  set req.url = "/signatures/jane.png?v=1";
  set resp.status = 200;
  testing.call_subroutine("vcl_deliver");
  assert.equal(resp.http.X-Robots-Tag, "noindex, noimageindex");
}

// @scope: deliver
// @suite: other media stays indexable
sub test_other_media_is_indexable {
  set req.url = "/original_images/signatures/course.png";
  set resp.status = 200;
  testing.call_subroutine("vcl_deliver");
  assert.is_notset(resp.http.X-Robots-Tag);
}
