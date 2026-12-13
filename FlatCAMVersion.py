# ###########################################################
# FlatCAM: 2D Post-processing for Manufacturing            #
# http://flatcam.org                                       #
# Author: Juan Pablo Caram (c)                             #
# Date: 2/5/2014                                           #
# MIT Licence                                              #
# ###########################################################

# ################################################
#  FlatCAM - Version settings                   #
# ################################################
#
# Portable AppImage build (x86_64, Debian >= 12,
# Ubuntu >= 22.04) packaged by Eric Champagne (2026).
#

import logging

version = {
    "number": 8.5,
    "date": (2016, 7, 1),  # Year, Month, Day
    "name": None,
    "release": False,
}


def setup(app):
    app.version = version["number"]
    app.version_date = version["date"]
    if version["release"]:
        app.log.setLevel(logging.WARNING)
    else:
        app.log.setLevel(logging.DEBUG)

    if version["name"] is None and version["release"] is False:
        app.version_name = "MCP Edition"
    else:
        app.version_name = version["name"]
