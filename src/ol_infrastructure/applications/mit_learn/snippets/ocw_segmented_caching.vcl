# Fetch OCW course zip and ova files in segments. Cached whole, a file over
# 2 GB fails with "503 Response object too large". ocw_site does the same for
# the OCW domains. The Image Optimizer and the gzip policy, which both turn
# segmented caching off, never see these file types.
#
# Runs after "Route OCW courses to S3" rewrites /courses/o/ to /ocw-course-v3/.
# A shield POP sees the rewritten path. Every other request resets the flag,
# so the Learn 404 page that a missing file restarts into is fetched whole.
if (req.url.path ~ "^/ocw-course-v3/" && req.url.ext ~ "(?i)^(?:zip|ova)\z") {
  set req.enable_segmented_caching = true;
} else {
  set req.enable_segmented_caching = false;
}
