-- The custom thumbnail of a posted Short (CLP-149): after the upload, the publisher sends
-- the approved version's thumbnail (YouTube `thumbnails.set`, commentary accounts only).
--
-- thumbnail: 'set' (the platform took it), 'failed' (it did not; the post stays posted and
-- one alert asks a human to set it by hand), 'none' (the version has no thumbnail file, so
-- nothing was sent), NULL (not tried: the account takes no custom thumbnail, or the post is
-- not posted yet, or it was posted before CLP-149).
-- thumbnail_error: why it failed, short and without secrets (HTTP status and the API's
-- reasons); NULL otherwise.

ALTER TABLE posts ADD COLUMN thumbnail TEXT
    CHECK (thumbnail IS NULL OR thumbnail IN ('set', 'failed', 'none'));
ALTER TABLE posts ADD COLUMN thumbnail_error TEXT;
