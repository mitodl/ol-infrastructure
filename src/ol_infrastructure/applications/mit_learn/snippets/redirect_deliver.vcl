if (obj.status == 601) {
  set obj.status = 301;
  set obj.http.Location = "https://" + req.http.host + req.http.redirect_dest;
  # Chrome treats a 301 with no Cache-Control as fresh forever. A week's
  # max-age lets a redirect still be changed or removed.
  set obj.http.Cache-Control = "max-age=604800";
  return(deliver);
}
