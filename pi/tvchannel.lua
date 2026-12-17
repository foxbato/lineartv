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
--
-- Options (--script-opts-append=tvchannel-NAME=VALUE):
--   stream  the channel's address
--   bars    the image shown meanwhile
--   retry   seconds between checks (default 5)

local stream = mp.get_opt("tvchannel-stream")
local bars = mp.get_opt("tvchannel-bars")
local every = tonumber(mp.get_opt("tvchannel-retry") or "") or 5

local showing = nil     -- "stream" or "bars": what mpv was last told to play
local checking = false

local function load(what)
    showing = what
    mp.commandv("loadfile", what == "stream" and stream or bars, "replace")
end

local function back()
    mp.msg.warn("tvchannel: the stream is back")
    load("stream")
end

-- Is the server sending? For http, ask with curl (any 2xx answer counts; it
-- stops after 3 s since the stream never ends), so a server that's still down
-- doesn't make the bars blink. Anything else is simply tried again.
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
        args = {"curl", "-s", "-o", "/dev/null", "-m", "3", "-w", "%{http_code}", stream},
        playback_only = false,
        capture_stdout = true,
        capture_stderr = true,
    }, function(success, result)
        checking = false
        if showing ~= "bars" then
            return
        end
        local code = (result and result.stdout) or ""
        if code:match("^2%d%d") then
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

mp.register_script_message("tvchannel-tune", function(url)
    if url and url ~= "" then
        stream = url
        load("stream")
    end
end)

mp.add_periodic_timer(every, check)

if not stream or stream == "" or not bars or bars == "" then
    mp.msg.error("tvchannel: tvchannel-stream and tvchannel-bars must be set")
else
    load("stream")
end
