[[ $- == *i* ]] || return

HISTCONTROL=ignoreboth
shopt -s histappend checkwinsize
PS1='\[\e[01;32m\]\u@\h\[\e[00m\]:\[\e[01;34m\]\w\[\e[00m\]\$ '
eval "$(dircolors -b)"
alias ls='ls --color=auto'
alias grep='grep --color=auto'
alias ll='ls -alF'
alias la='ls -A'
alias l='ls -CF'
. ~/.bash_aliases
. /usr/share/bash-completion/bash_completion
