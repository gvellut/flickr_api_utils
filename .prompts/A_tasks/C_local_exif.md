exiftool extract de fichiers locaux => sqlite

currently in flickr-img local-exif in /Users/guilhem/dev/projects/website/blog-vellut.com
transfer to here : local exif
remove the command from there
path in the db : relative to local-photo-folder


Also implement a match-exif in the model of flickr-img match-exif from /Users/guilhem/dev/projects/website/blog-vellut.com
inputs : the local exif + flickr exif db
outputs : a new SQLlite db  : separate single match, multiple mach, no match tables with the corresponding match / matches ( in 1-n) with columns path (from the local exif db) and Flcikr ID

Keep th existinge match-exif there (does additional stuff with md, specific to that project)
