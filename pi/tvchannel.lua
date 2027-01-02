-- tvchannel.lua: keep the TV on colour bars whenever the channel isn't playing.
--
-- Loaded by tvchannel.sh. mpv stays running (--idle): it plays the stream, and
-- when the stream stops or can't be reached it shows the bars image, checks
-- every few seconds whether the server is sending again, and switches back.
-- So the screen never falls back to the Linux console.
--
-- tvremote.py changes channels through mpv's control socket:
--   script-message tvchannel-tune URL        play this stream instead
--   script-message tvchannel-osd TEXT [SECS]  show TEXT top-right (the channel number)
--   script-message tvchannel-standby on|off   standby: the stream stops and the
--                                             screen goes black (no bars); tuning wakes it
--
-- Options (--script-opts-append=tvchannel-NAME=VALUE):
--   stream  the channel's address
--   bars    the image shown meanwhile
--   black   the image shown in standby (default: black.png next to bars)
--   retry   seconds between checks (default 5)
--   start   seconds a channel has to start playing before it gets the bars (default 8)
--   stall   seconds the picture may stand still before the bars (default 10)
--   reconnect  HH:MM (the box's local time) to reconnect every day, so no
--           connection runs into the stream clock's 26.5-hour limit at a
--           random moment; "off" never (default 00:00)
--   status  file saying whether the server can be reached, for tvremote's
--           display (default /run/tvchannel/status): "err" while the stream's
--           address can't be connected to at all, else "ok"
--
-- A channel the server knows but isn't airing accepts the connection and then
-- sends nothing, so mpv never reports an error: without the start and stall
-- watchdogs the last picture would just freeze.

local utils = require "mp.utils"

-- keep mpv's picture open even with nothing loaded, so the Linux console
-- never shows through (in standby, or if a file can't be opened)
mp.set_property("force-window", "yes")

local stream = mp.get_opt("tvchannel-stream")
local bars = mp.get_opt("tvchannel-bars")
local black = mp.get_opt("tvchannel-black") or (bars or ""):gsub("[^/]*$", "black.png")
local every = tonumber(mp.get_opt("tvchannel-retry") or "") or 5
local startwait = tonumber(mp.get_opt("tvchannel-start") or "") or 8
local stallwait = tonumber(mp.get_opt("tvchannel-stall") or "") or 10
local statusfile = mp.get_opt("tvchannel-status") or "/run/tvchannel/status"
local dailyat = mp.get_opt("tvchannel-reconnect") or "00:00"
local MINBYTES = 50000  -- a check counts the stream as back once this much arrives in 3 s

local showing = nil     -- "stream", "bars" or "off" (standby): what mpv was last told to play
local checking = false
local loadedat = 0      -- when the stream was last loaded
local lastpos = nil     -- its playback position, and when that last moved
local movedat = nil

-- "err" or "ok" in the status file, written only when it changes
local status = nil
local function setstatus(what)
    if what == status then
        return
    end
    local f = io.open(statusfile .. ".tmp", "w")
    if f then
        f:write(what .. "\n")
        f:close()
        if os.rename(statusfile .. ".tmp", statusfile) then
            status = what
        end
    end
end

-- black for standby: black.png if it's there, else one drawn by mpv itself
local function blackscreen()
    if black ~= "" and utils.file_info(black) then
        return black
    end
    return "av://lavfi:color=c=black:s=720x480:r=1"
end

local function load(what)
    if what ~= "test" and showing == "test" then
        setstatus("ok")         -- the test pattern is over
    end
    showing = what
    if what == "stream" then
        loadedat, lastpos, movedat = mp.get_time(), nil, nil
    end
    local file = (what == "stream" and stream) or (what == "off" and blackscreen()) or bars
    mp.commandv("loadfile", file, "replace")
end

local function back()
    mp.msg.warn("tvchannel: the stream is back")
    setstatus("ok")
    load("stream")
end

-- Is the server sending? For http, ask with curl for 3 s (the stream never
-- ends): it's back when the answer is 2xx and video data actually arrived (a
-- channel that isn't airing answers but sends nothing), so a server that's
-- still down doesn't make the bars blink. Anything else is simply tried again.
local function check()
    if showing ~= "bars" or checking then
        return
    end
    if not stream:match("^https?://") then
        back()
        return
    end
    checking = true
    mp.command_native_async({
        name = "subprocess",
        args = {"curl", "-s", "-o", "/dev/null", "-m", "3", "-w", "%{http_code} %{size_download}", stream},
        playback_only = false,
        capture_stdout = true,
        capture_stderr = true,
    }, function(success, result)
        checking = false
        if showing ~= "bars" then
            return
        end
        local out = (result and result.stdout) or ""
        local code, got = out:match("^(%d+) (%d+)")
        -- curl's code 000: no answer at all (no network, server down, wrong
        -- address); any HTTP answer means the server is there
        if code == "000" then
            setstatus("err")
        elseif code then
            setstatus("ok")
        end
        if code and code:match("^2%d%d") and tonumber(got) >= MINBYTES then
            back()
        elseif result and result.error_string == "init" then
            back()              -- curl couldn't be started: just try the stream
        end
    end)
end

mp.register_event("end-file", function(event)
    -- "stop" and "redirect": this script replaced the file itself; "quit": mpv is closing
    if event.reason == "stop" or event.reason == "redirect" or event.reason == "quit" then
        return
    end
    if showing == "stream" then
        local why = tostring(event.reason)
        if event.error then
            why = why .. ": " .. tostring(event.error)
        end
        mp.msg.warn("tvchannel: the stream stopped (" .. why .. "); colour bars until it's back")
        load("bars")
    end
end)

-- the channel number, top-right in big green digits like an 80s TV
local osd = mp.create_osd_overlay("ass-events")
osd.res_x, osd.res_y = 720, 480
local osd_timer = nil

local function showtext(text, secs)
    if osd_timer then
        osd_timer:kill()
    end
    osd.data = "{\\an9\\pos(684,36)\\fnDejaVu Sans Mono\\fs64\\b1\\1c&H33FF33&\\3c&H000000&\\bord3\\shad0}"
        .. tostring(text):gsub("[{}\\]", "")
    osd:update()
    osd_timer = mp.add_timeout(tonumber(secs) or 3, function()
        osd:remove()
    end)
end

mp.register_script_message("tvchannel-osd", function(text, secs)
    showtext(text or "", secs)
end)

mp.register_script_message("tvchannel-standby", function(state)
    if state == "on" and showing ~= "off" then
        mp.msg.warn("tvchannel: standby")
        if osd_timer then
            osd_timer:kill()
        end
        osd:remove()
        load("off")
    elseif state == "off" and showing == "off" then
        mp.msg.warn("tvchannel: on again")
        load("stream")
    end
end)

-- colour bars as a test pattern: they stay up (no switching back to the
-- channel) until turned off, or the channel is changed. tvremote's display
-- reads bArS meanwhile (the status file says "test")
mp.register_script_message("tvchannel-test", function(state)
    if state == "toggle" or not state or state == "" then
        state = (showing == "test") and "off" or "on"
    end
    if state == "on" and showing ~= "test" then
        mp.msg.warn("tvchannel: colour bars (test pattern)")
        load("test")
        setstatus("test")
    elseif state == "off" and showing == "test" then
        mp.msg.warn("tvchannel: test pattern off")
        load("stream")
    end
end)

mp.register_script_message("tvchannel-tune", function(url)
    if url and url ~= "" then
        if url ~= stream then
            setstatus("ok")     -- a new address: unknown until it's tried
        end
        stream = url
        load("stream")
    end
end)

-- the watchdogs: a channel that doesn't start, or a picture that stops moving
-- Reconnecting, without the bars first: a fresh connection usually plays
-- at once; the start watchdog shows the bars if it doesn't
local reconnectedat = -1000
local function reconnect(why)
    mp.msg.warn("tvchannel: " .. why .. "; reconnecting")
    reconnectedat = mp.get_time()
    load("stream")
end

mp.observe_property("time-pos", "number", function(_, pos)
    if showing == "stream" and pos and pos ~= lastpos then
        -- the stream's timestamps count in 33 bits and start again from 0
        -- every 26.5 hours; a player that was watching across it stalls, so
        -- start afresh as soon as time jumps back
        if lastpos and pos < lastpos - 30 then
            reconnect(string.format("the stream's clock jumped back (%.0f -> %.0f s; it wraps every 26.5 hours)",
                                    lastpos, pos))
            return
        end
        lastpos, movedat = pos, mp.get_time()
        setstatus("ok")
    end
end)

mp.add_periodic_timer(1, function()
    if showing ~= "stream" then
        return
    end
    local now = mp.get_time()
    if movedat == nil and now - loadedat >= startwait then
        mp.msg.warn("tvchannel: the channel hasn't started after " .. startwait .. " s; colour bars until it's sending")
        load("bars")
    elseif movedat ~= nil and now - movedat >= stallwait then
        if now - reconnectedat > 60 then
            -- first try a fresh connection (it clears most stalls at once)
            reconnect("the picture stopped for " .. stallwait .. " s")
        else
            mp.msg.warn("tvchannel: the picture stopped for " .. stallwait .. " s again; colour bars until it's back")
            load("bars")
        end
    end
end)

mp.add_periodic_timer(every, check)

-- The daily reconnect. MPEG-TS timestamps wrap every 26.5 hours, and FFmpeg
-- only keeps correcting a wrap until the stream's clock gets back to just
-- before where the connection started: a connection older than about 26.5
-- hours jumps back and freezes. Reconnecting once a day at a chosen time (a
-- second of black) keeps every connection younger than that.
local dailydone = nil
if dailyat:match("^%d%d?:%d%d$") then
    local hh, mm = dailyat:match("^(%d+):(%d+)$")
    local want = string.format("%02d:%02d", tonumber(hh), tonumber(mm))
    mp.add_periodic_timer(15, function()
        local today = os.date("%Y-%m-%d")
        if os.date("%H:%M") ~= want or dailydone == today then
            return
        end
        dailydone = today
        if showing == "stream" and mp.get_time() - loadedat > 300 then
            reconnect(string.format("daily reconnect at %s (connected %.1f h)", want,
                                    (mp.get_time() - loadedat) / 3600))
        end
    end)
elseif dailyat ~= "off" then
    mp.msg.error("tvchannel: tvchannel-reconnect should be HH:MM or off, not " .. dailyat)
end

setstatus("ok")

if not stream or stream == "" or not bars or bars == "" then
    mp.msg.error("tvchannel: tvchannel-stream and tvchannel-bars must be set")
else
    load("stream")
end
