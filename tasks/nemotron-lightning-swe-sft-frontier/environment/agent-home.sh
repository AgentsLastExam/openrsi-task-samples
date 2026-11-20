# Apptainer sources this at every exec (/.singularity.d/env). Under
# --containall HOME is the host user's path on a 64 MiB private tmpfs, and
# Apptainer refuses HOME from --env, so the harness's HOME=/home/agent never
# arrives. Where the run binds the persistent agent home (Work), HOME points
# there; elsewhere (the Judge) nothing changes.
if [ -d /home/agent ] && [ -w /home/agent ]; then
    HOME=/home/agent
    export HOME
fi
