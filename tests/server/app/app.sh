#!/bin/sh
# migrate notes its version in a volume. Anything else is a service: it answers in /ready when it is healthy.
version=$(cat /version)
behavior=$(cat /behavior)
trap 'exit 0' TERM
# None of this can reach GitHub.
echo "starting $version with the password $PASSWORD"

if [ "$1" = migrate ]; then
  case $behavior in
    migration-fails) echo "the table of $PASSWORD does not exist"; exit 1 ;;
    slow-migration) sleep 12 & wait $! ;;
  esac
  echo "$version" >> /data/migrations
  exit
fi

# What was migrated when it started.
tail -n 1 /data/migrations > /www/migrated 2> /dev/null
echo "$version" > /www/version
case $behavior in
  crash) exit 3 ;;
  unhealthy) ;;
  slow) (sleep 8; touch /www/ready) & ;;
  # To see what happens when a version that ran well does not work anymore.
  breakable) [ -e /data/broken ] || touch /www/ready ;;
  *) touch /www/ready ;;
esac
httpd -f -p 3000 -h /www & wait $!
