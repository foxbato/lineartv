-- tvchannel.lua: keep the TV on colour bars whenever the channel isn't playing.
--
-- Loaded by tvchannel.sh. mpv stays running (--idle): it plays the stream, and
-- when the stream stops or can't be reached it shows the bars image, checks
-- every few seconds whether the server is sending again, and switches back.
-- So the screen never falls back to the Linux console.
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

mp.add_periodic_timer(every, check)

if not stream or stream == "" or not bars or bars == "" then
    mp.msg.error("tvchannel: tvchannel-stream and tvchannel-bars must be set")
else
    load("stream")
end
