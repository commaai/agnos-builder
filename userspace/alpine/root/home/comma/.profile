[ -z "$BASH_VERSION" ] || . ~/.bashrc

# Ubuntu's PAM shows this for a login over ssh
[ -z "$SSH_TTY" ] || [ -n "$TMUX" ] || run-parts /etc/update-motd.d
