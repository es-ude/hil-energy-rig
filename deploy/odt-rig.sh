# /etc/profile.d/odt-rig.sh -- rigctl, rigd, rig-run bare on the PATH
case ":$PATH:" in
    *:/opt/odt-energy-rig/.venv/bin:*) ;;
    *) PATH="$PATH:/opt/odt-energy-rig/.venv/bin" ;;
esac
