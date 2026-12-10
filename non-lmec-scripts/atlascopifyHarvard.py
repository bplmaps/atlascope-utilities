#!/usr/bin/env python3
"""download-inputs for a Harvard Library IIIF image; run the later steps with modern-workflow/atlascopify.py."""

import argparse
import hashlib
import json
import os

import requests
from osgeo import gdal

parser = argparse.ArgumentParser(description='Download inputs for a Harvard Library map georeferenced in Allmaps.')
parser.add_argument('-id', '--identifier', required=True,
                    help='Harvard image id, e.g. drs:3764714', dest='identifier')
args = parser.parse_args()

TEMPLATE = "https://raw.githubusercontent.com/bplmaps/atlascope-utilities/master/modern-workflow/template.json"


def get(url, **kwargs):
    response = requests.get(url, timeout=600, **kwargs)
    response.raise_for_status()
    return response


def downloadImage(imageService, imgFile):
    # the server shrinks a whole-image request to 5000 px on the long side, so the
    # full size (which the annotation's pixel coordinates refer to) is assembled from tiles
    gdal.UseExceptions()
    info = get(f'{imageService}/info.json').json()
    width, height = info['width'], info['height']
    size = info['tiles'][0]['width']
    part = imgFile + '.part'
    out = gdal.GetDriverByName('GTiff').Create(part, width, height, 3, gdal.GDT_Byte, ['COMPRESS=LZW'])
    for y in range(0, height, size):
        for x in range(0, width, size):
            w, h = min(size, width - x), min(size, height - y)
            tile = get(f'{imageService}/{x},{y},{w},{h}/{w},/0/default.jpg')
            gdal.FileFromMemBuffer('/vsimem/tile.jpg', tile.content)
            source = gdal.Open('/vsimem/tile.jpg')
            if (source.RasterXSize, source.RasterYSize) != (w, h):
                raise RuntimeError(f'Tile at {x},{y} came back {source.RasterXSize}x{source.RasterYSize}, expected {w}x{h}')
            for band in (1, 2, 3):
                pixels = source.GetRasterBand(min(band, source.RasterCount)).ReadRaster()
                out.GetRasterBand(band).WriteRaster(x, y, w, h, pixels)
            source = None
        print(f'   rows {min(y + size, height)}/{height}')
    out = None
    os.replace(part, imgFile)


def downloadInputs(identifier):
    for directory in ['tmp/img', 'tmp/annotations/transformed', 'tmp/warped', 'output']:
        os.makedirs(directory, exist_ok=True)

    imageService = f'https://mps.lib.harvard.edu/assets/images/{identifier}'
    # Allmaps names an image by the first 16 characters of the SHA-1 of its IIIF URL
    imageHash = hashlib.sha1(imageService.encode()).hexdigest()[:16]
    items = get(f'https://annotations.allmaps.org/images/{imageHash}').json()['items']

    # atlascopify.py finds the image from the last 9 characters of partOf[0].id
    fileName = identifier.split(':')[-1].zfill(9)[-9:]

    print(f"\nBeginning to download {len(items)} annotations...\n")
    for item in items:
        print(f"⤵️ Downloading annotation {item['id']}")
        annotation = get(item['id']).json()
        annotation['target']['source']['partOf'] = [{'id': f'{imageService}/canvas/{fileName}', 'type': 'Canvas'}]
        with open(f"tmp/annotations/{item['id'][-16:]}.json", 'w') as f:
            json.dump(annotation, f)

    imgFile = f'tmp/img/{fileName}.tif'
    if os.path.isfile(imgFile):
        print(f'⏭️ Skipping {imgFile}, already exists...')
    else:
        print(f'⤵️ Downloading image {imageService}')
        downloadImage(imageService, imgFile)

    with open('output/tileset.json', 'w') as f:
        json.dump(get(TEMPLATE).json(), f, indent=2)

    print("✅   Inputs downloaded. Next: atlascopify.py --step allmaps-transform")


if __name__ == "__main__":
    downloadInputs(args.identifier)
