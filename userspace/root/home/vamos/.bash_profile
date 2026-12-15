export EDITOR='vim'

[ -f $HOME/.profile ] && source $HOME/.profile
[ -f $HOME/.bashrc ] && source $HOME/.bashrc

# Interactive shells start in /data.
if [ -d /data ] ; then
  cd /data
fi
