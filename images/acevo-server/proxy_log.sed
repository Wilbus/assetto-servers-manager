# What the HTTP port's proxy logs, made safe to put in the server's log. The manager
# reads that for the Players list, and strangers choose some of what nginx writes.
#
# A line over 4 KB is not written in one piece, so another can land in it, and the rest
# then starts a line of its own: without the label, it could pass for the server's.
# Hence the limit on length, which must come before the label.
s/[^[:print:]]/?/g
s/, server: .*//
s/^\(.\{300\}\).*/\1.../
s/^/[proxy] /
