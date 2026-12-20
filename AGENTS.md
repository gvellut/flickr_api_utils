# Flickr API Utils

Some tools to manage Flickr data using the API + some utilities to manage local photo library + correspondance between the 2.
The Flickr utilities manage photos for a single account (the one who owns the API key).

Ultimately, Flickr will not be used and only the local utilities will be used to manage a photo library, with the Flickr utilities either kept as legacy or removed entirely. Newly added commands are to support that new workflow.

## python lint / formatting

After a modification run :

```
ruff check --fix
ruff format
```

And fix the issues that come up.
