exiftool extract de fichiers locaux => sqlite

currently in flickr-img local-exif in /Users/guilhem/dev/projects/website/blog-vellut.com
transfer to here : local exif
remove the command from there
path in the db : relative to local-photo-folder (alrady the dcase for the flickr-img local-exif )


Also implement a photo match-exif in the model of flickr-img match-exif from /Users/guilhem/dev/projects/website/blog-vellut.com
inputs : the local exif + flickr exif db
+ the confirm and otheer params of the original match-exif
will try to match flickr image with local image from POV of flickr image : multiple matches means Flcikr image has multiple local image candiates ; no match : Flickr image did not find any matching local image. The goal is trying to have a local match for every Flickr image.
outputs : a new SQLlite db  : if already exists do not overwirte by default : if --create flag passed : create a new one (with _<time> suffix). Otherwise, error and abort. With --overwrite flag : can overwirte the db (tables are not conserved)
separate tables for 
single match  with the corresponding match with columns path (from the local exif db) and Flickr ID.
multiple mach : Flickr ID (can be presnet multiple times) with the corresponding local matches
no match : single Flickr id column

At the end print summary : number of single match, number of multiple matchs, number of no match (by year for that one).

Keep the existing match-exif there (does additional stuff with md, specific to that project)

Create a photo backup subset with -n <<int> param : 
input : the flickr backup DB
it will export a CSV with list of photo IDs : n per year (depending on upload date ; normally a column in the backup DB) or less than n if not enough photos for the year. at random during the year.

photo match-exif : can take an optional param that points to the csv so the match attempts are restricted to that. 
