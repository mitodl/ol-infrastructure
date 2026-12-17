# Stream OCW course videos to the client as they arrive from the bucket, so
# playback starts before the whole file is cached. ocw_site does the same for
# the OCW domains. vcl_recv has already rewritten /courses/o/ to /ocw-course-v3/.
if (req.url.path ~ "^/ocw-course-v3/" && req.url.ext ~ "(?i)^mp4\z") {
  set beresp.do_stream = true;
}
