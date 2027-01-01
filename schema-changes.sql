-- Linear TV: every database change since the original mkshow.py, in one place.
-- Safe to run more than once (MariaDB's IF [NOT] EXISTS).
-- MariaDB only: an SQLite database (LINEARTV_SQLITE) adds what it needs by itself.

-- schedule: day name, the content that airs, and the slot length
ALTER TABLE schedule
  ADD COLUMN IF NOT EXISTS day VARCHAR(16) AFTER channel,
  ADD COLUMN IF NOT EXISTS contentid INT AFTER episodeid,
  ADD COLUMN IF NOT EXISTS length INT AFTER minute;

-- content: vertical crop offset (addcontent.py autocrop sets it)
ALTER TABLE content ADD COLUMN IF NOT EXISTS cropy INT NULL AFTER cropx;

-- content: audio fingerprint of a commercial (duplicate detection)
ALTER TABLE content ADD COLUMN IF NOT EXISTS fingerprint MEDIUMTEXT NULL;

-- columns from approaches that were dropped along the way
ALTER TABLE schedule
  DROP COLUMN IF EXISTS year,
  DROP COLUMN IF EXISTS manual,
  DROP COLUMN IF EXISTS onlydate;

-- existing rows made from numeric days (0 = Sunday) -> day names
UPDATE schedule SET day = ELT(day + 1, 'sun','mon','tue','wed','thu','fri','sat')
  WHERE day REGEXP '^[0-6]$';

-- slot lengths for existing rows
UPDATE schedule s JOIN content c ON c.id = s.contentid
  SET s.length = c.timeslotlen WHERE s.length IS NULL;

-- channels
CREATE TABLE IF NOT EXISTS channels (
  number INT PRIMARY KEY,
  name VARCHAR(255) NOT NULL,
  enabled TINYINT NOT NULL DEFAULT 1,
  rf VARCHAR(32) NULL,
  notes VARCHAR(1024) NULL,
  bumperset VARCHAR(255) NULL,
  logo VARCHAR(1024) NULL,
  regendone TEXT NULL,
  callsign VARCHAR(8) NULL,    -- short name for guides (EPG Jr: 5 characters)
  logosecs INT NULL,           -- logo: seconds on screen (default 15)
  logopos VARCHAR(16) NULL,    -- logo: corner br/bl/tr/tl (default br)
  logosize VARCHAR(16) NULL,   -- logo: small/medium/large or % of picture height
  logomargin INT NULL          -- logo: % in from the edges (default 8)
);

-- channels created before call signs existed
ALTER TABLE channels ADD COLUMN IF NOT EXISTS callsign VARCHAR(8) NULL;

-- channel logo settings (the logo file itself is the existing "logo" column)
ALTER TABLE channels
  ADD COLUMN IF NOT EXISTS logosecs INT NULL,
  ADD COLUMN IF NOT EXISTS logopos VARCHAR(16) NULL,
  ADD COLUMN IF NOT EXISTS logosize VARCHAR(16) NULL,
  ADD COLUMN IF NOT EXISTS logomargin INT NULL;

-- seasons: channel NULL = the shared default set
CREATE TABLE IF NOT EXISTS seasons (
  id INT PRIMARY KEY,
  channel INT NULL,
  name VARCHAR(64) NOT NULL,
  startweek INT NOT NULL,
  endweek INT NULL             -- NULL = until the next season starts
);

-- the plan: which category airs when, per channel
CREATE TABLE IF NOT EXISTS plan (
  id INT PRIMARY KEY,
  channel INT NOT NULL,
  days VARCHAR(32) NOT NULL,   -- day names, e.g. mon,tue,wed,thu,fri
  starttime INT NOT NULL,      -- seconds after midnight
  endtime INT NOT NULL,
  category VARCHAR(255) NOT NULL,
  season VARCHAR(64) NULL      -- NULL = all year
);

-- descriptions from the web (metadata.py): which TVmaze show / TMDB movie each one matched
ALTER TABLE shows ADD COLUMN IF NOT EXISTS tvmazeid INT NULL;
ALTER TABLE shows ADD COLUMN IF NOT EXISTS tmdbid INT NULL;
ALTER TABLE shows ADD COLUMN IF NOT EXISTS metasource VARCHAR(8) NULL;   -- tvmaze or tmdb
ALTER TABLE content ADD COLUMN IF NOT EXISTS tmdbid INT NULL;

-- commercial categories that are restricted: a commercial in one only airs during a show or
-- timeslot (plan block) in that category (e.g. toy ads only in kids' programmes)
-- (no longer used: replaced by ad categories below; harmless to keep)
CREATE TABLE IF NOT EXISTS adcategories (
  name VARCHAR(64) NOT NULL PRIMARY KEY,   -- lower case
  restricted TINYINT(1) NOT NULL DEFAULT 0
);

-- Ad categories: which commercials a show, movie or plan block plays (matched
-- against commercials' categories). Empty = any commercial.
ALTER TABLE shows   ADD COLUMN IF NOT EXISTS adcats VARCHAR(255) NULL;
ALTER TABLE content ADD COLUMN IF NOT EXISTS adcats VARCHAR(255) NULL;   -- used for movies
ALTER TABLE plan    ADD COLUMN IF NOT EXISTS adcats VARCHAR(255) NULL;

-- Cut full-frame (16:9) parts (an uploader's intro/outro around a framed
-- picture) when autogen finds a show's breaks.
ALTER TABLE shows ADD COLUMN IF NOT EXISTS cutwide TINYINT(1) NULL;

-- OP / ED (opening and ending theme) clips: library items of type 'op' and
-- 'ed'. A show picks one of each and where they go; an episode or movie can
-- use another clip (its id) or none (0); NULL = the show's.
ALTER TABLE shows   ADD COLUMN IF NOT EXISTS opid INT NULL;
ALTER TABLE shows   ADD COLUMN IF NOT EXISTS edid INT NULL;
ALTER TABLE shows   ADD COLUMN IF NOT EXISTS opplace VARCHAR(8) NULL;   -- before (default), break, cold
ALTER TABLE shows   ADD COLUMN IF NOT EXISTS edplace VARCHAR(8) NULL;   -- after (default), final
ALTER TABLE content ADD COLUMN IF NOT EXISTS opid INT NULL;
ALTER TABLE content ADD COLUMN IF NOT EXISTS edid INT NULL;

-- Pictures wider than 4:3 (e.g. a 16:9 clip): letterbox (default), centercut
-- or squeeze. Per show, and per library item (NULL = its show's, or letterbox).
ALTER TABLE shows   ADD COLUMN IF NOT EXISTS wide VARCHAR(10) NULL;
ALTER TABLE content ADD COLUMN IF NOT EXISTS wide VARCHAR(10) NULL;

-- autogen black sensitivity per show (1-5; NULL = normal, 3)
ALTER TABLE shows ADD COLUMN IF NOT EXISTS blacklevel TINYINT NULL;

-- autogen: the first break no sooner than this many seconds into the programme (NULL = 300, 5 minutes)
ALTER TABLE shows ADD COLUMN IF NOT EXISTS firstbreak SMALLINT NULL;

-- audio language / track choice: a channel's preferred language; a show's or item's own (language or #N)
ALTER TABLE channels ADD COLUMN IF NOT EXISTS audiolang VARCHAR(8) NULL;
ALTER TABLE shows ADD COLUMN IF NOT EXISTS audiolang VARCHAR(8) NULL;
ALTER TABLE content ADD COLUMN IF NOT EXISTS audiolang VARCHAR(8) NULL;

-- loudness normalizing: measured loudness per file, a manual adjustment per item, a target per channel
ALTER TABLE content ADD COLUMN IF NOT EXISTS loudness TEXT NULL;
ALTER TABLE content ADD COLUMN IF NOT EXISTS gainadj DOUBLE NULL;
ALTER TABLE channels ADD COLUMN IF NOT EXISTS loudtarget VARCHAR(8) NULL;

-- composite filter per channel: light / strong (NULL = off)
ALTER TABLE channels ADD COLUMN IF NOT EXISTS composite VARCHAR(8) NULL;
-- news inserts: a news slot (seconds) at the end of a block; the channel's newscast folder and max age (hours)
ALTER TABLE plan ADD COLUMN IF NOT EXISTS news SMALLINT NULL;
ALTER TABLE channels ADD COLUMN IF NOT EXISTS newsdir VARCHAR(1024) NULL;
ALTER TABLE channels ADD COLUMN IF NOT EXISTS newsmaxage SMALLINT NULL;

-- one airing a day per show (1), across the channel's blocks, while other shows can fill the slot
ALTER TABLE channels ADD COLUMN IF NOT EXISTS onceaday TINYINT NULL;

-- a program block's OP (a clip of type op), run at the start of the block
ALTER TABLE plan ADD COLUMN IF NOT EXISTS opid INT NULL;

-- playlist channels: a list of clips played over and over, no slots or commercials
ALTER TABLE channels ADD COLUMN IF NOT EXISTS kind VARCHAR(16) NULL;        -- playlist (NULL = scheduled)
ALTER TABLE channels ADD COLUMN IF NOT EXISTS playorder VARCHAR(8) NULL;    -- shuffle (NULL = in order)
CREATE TABLE IF NOT EXISTS playlist (
    id INT AUTO_INCREMENT PRIMARY KEY,
    channel INT NOT NULL,
    pos INT NOT NULL,
    kind VARCHAR(8) NOT NULL,          -- item / show / folder
    ref VARCHAR(1024) NOT NULL,        -- content id / show id / folder path
    KEY (channel)
);

-- scrambled channel (sync suppression look and sync buzz): sync (NULL = clear)
ALTER TABLE channels ADD COLUMN IF NOT EXISTS scramble VARCHAR(8) NULL;
-- and a show's own composite filter, for its episodes: off / light / strong (NULL = the channel's)
ALTER TABLE shows ADD COLUMN IF NOT EXISTS composite VARCHAR(8) NULL;

-- seasonal ad categories: a category's commercials only air in these ISO weeks (e.g. xmas: 48-53)
CREATE TABLE IF NOT EXISTS adwindows (
  category VARCHAR(64) NOT NULL PRIMARY KEY,   -- lower case
  weeks VARCHAR(64) NOT NULL                   -- e.g. 48-53, 50-2, 1,14-16
);

-- music videos (content type 'musicvideo'): plan blocks with category music or music:NAME pack
-- them into half hours. A block's commercial time per half hour in seconds (NULL = the channel's usual)
ALTER TABLE plan ADD COLUMN IF NOT EXISTS adtime SMALLINT NULL;
-- which music videos aired when, so each one airs before any repeats (written by the day builds)
CREATE TABLE IF NOT EXISTS musicplays (
  channel INT NOT NULL,
  contentid INT NOT NULL,
  airdate DATE NOT NULL,
  start INT NOT NULL,                          -- seconds after midnight
  KEY (channel, contentid),
  KEY (channel, airdate)
);

-- dark blocks (plan category dark or dark:snow|black|bars|testcard): the channel goes off the air.
-- The sign-off clip (content type 'signoff') plays at the start, the sign-on clip ('signon') ends
-- at the block's end. NULL = the first such clip in the library, 0 = none
ALTER TABLE plan ADD COLUMN IF NOT EXISTS signoffid INT NULL;
ALTER TABLE plan ADD COLUMN IF NOT EXISTS signonid INT NULL;

-- short shows: how many episodes air back to back in each of the show's slots (NULL = 1), e.g. two
-- 11-minute episodes in a 30-minute slot, built as one slot with a break between them
ALTER TABLE shows ADD COLUMN IF NOT EXISTS perslot SMALLINT NULL;
