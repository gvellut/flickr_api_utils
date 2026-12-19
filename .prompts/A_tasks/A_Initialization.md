Create a subcommand flickr_api_utils local exif

It will download Flickr Exif using the Flickr API.
It is modeled after command flickr-img exif /Users/guilhem/dev/projects/website/blog-vellut.com except it takes as input the image IDs in SQLite DB produced by 
backup photos of /Users/guilhem/dev/projects/github/flickr_maps

- 1 input : the dev db location of the list of photos : DB_PATH = "/Volumes/CrucialX9Pro/projects/flickr_maps/data/flickr.sqlite3". Make it explicit. Possible to define also an envvar. create an .env (add to gitignore) and put that path there
- 1 output : the db location of the exif per photo : /Users/guilhem/dev/projects/website/blog-vellut.com/flickr-exif.sqlite. make it explicit. Possible to define also an envvar. create an .env (add to gitignore) and put that path there. Use the same format for the rows as that flickr-img exif command (do not reuse the code from that project : whatever code is needed, copy it here).

For each image in the input : read the ID, get the EXIF and create in the output DB.

it is possible that some of hte photos listed in the input IDs are no logner present (I deleted them). If you get an error consistent iwth that (see error codes of the API), no need to retry. Otherwise, for transient errors, you can retry a set number of times.
If phtoo already present in the output DB: no need to call getExif again (no --force on top either).

Pace the Flickr API alls : only 1 call at most every 1s and 100ms (so less than 3600 calls / hour).

crate a launch config for the call.
