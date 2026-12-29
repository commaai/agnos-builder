export EDITOR='vim'
export VIMINIT='source $MYVIMRC'
export MYVIMRC="~/.vimrc"

source $HOME/.profile

if [ -d "$OPENPILOT_DIR" ] && [ "$(tmux display-message -p '#{session_name}')" == "comma" ] ; then
  cd "$OPENPILOT_DIR"
fi
