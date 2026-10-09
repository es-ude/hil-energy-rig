# /etc/profile.d/hil-energy-rig.sh -- rigctl, rigd, rig-run bare on the PATH
case ":$PATH:" in
    *:/opt/hil-energy-rig/.venv/bin:*) ;;
    *) PATH="$PATH:/opt/hil-energy-rig/.venv/bin" ;;
esac
