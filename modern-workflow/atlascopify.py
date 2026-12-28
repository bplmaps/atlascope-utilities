#!/usr/bin/env python3

import argparse
import requests
import os
import json
import copy
import subprocess
from osgeo import gdal
import shapely as geom
from shapely.geometry import Polygon, MultiPolygon
from pyproj import Geod
import pandas as pd
import numpy as np
import geopandas as gpd
from pyproj import Transformer
from os import path
from functools import partial
import traceback
import glob
import csv
import hashlib

#########################################
#####                               #####
#####    SOURCE REPOSITORIES:       #####
#####    where annotations and      #####
#####    images are fetched from    #####
#####                               #####
#########################################

# Everything that depends on which repository an atlas comes from
# lives in one of these classes. To support a new repository,
# subclass `SourceRepository` and add it to `SOURCE_REPOSITORIES`.

TEMPLATE_URL = "https://raw.githubusercontent.com/bplmaps/atlascope-utilities/master/modern-workflow/template.json"

# maps each annotation (by Allmaps map ID) to the image file it warps;
# written by `download-inputs` and read by `warp-plates`
IMAGE_INDEX = "./tmp/image-index.json"


def get(url, **kwargs):
    response = requests.get(url, timeout=600, **kwargs)
    response.raise_for_status()
    return response


class SourceRepository:

    def annotationURLs(self, identifier):
        """Return the Allmaps annotation URLs for the item `identifier`."""
        raise NotImplementedError

    def imageId(self, annotation):
        """Return a short, filename-safe ID for the image an annotation georeferences."""
        raise NotImplementedError

    def downloadImage(self, annotation, imgFile):
        """Save the full-size image an annotation georeferences to `imgFile` as a TIFF."""
        raise NotImplementedError

    def description(self, identifier):
        """Return the `description` for tileset.json, or None if this repository can't supply one."""
        return None


class DigitalCommonwealth(SourceRepository):

    def annotationURLs(self, identifier):
        manifest = get(f'https://annotations.allmaps.org/?url=https://www.digitalcommonwealth.org/search/{identifier}/manifest.json').json()
        return [item['id'] for item in manifest['items']]

    def imageId(self, annotation):
        return annotation["target"]["source"]["id"].split("commonwealth:")[1][0:9]

    def downloadImage(self, annotation, imgFile):
        imgID = self.imageId(annotation)
        response = get(f"https://curator.digitalcommonwealth.org/api/filestreams/image/commonwealth:{imgID}?show_primary_url=true").json()
        img = get(response['file_set']['image_primary_url'], stream=True)
        with open(imgFile, 'wb') as fd:
            for chunk in img.iter_content(chunk_size=128):
                fd.write(chunk)

    def description(self, identifier):
        metadata = get(f"https://www.digitalcommonwealth.org/search/{identifier}/manifest.json").json()
        return f"{metadata['label']} ({metadata['metadata'][2]['value']}, {metadata['metadata'][1]['value']})"


class Harvard(SourceRepository):

    # identifiers are Harvard image IDs, e.g. drs:3764714

    def imageService(self, identifier):
        return f'https://mps.lib.harvard.edu/assets/images/{identifier}'

    def annotationURLs(self, identifier):
        # Allmaps names an image by the first 16 characters of the SHA-1 of its IIIF URL
        imageHash = hashlib.sha1(self.imageService(identifier).encode()).hexdigest()[:16]
        return [item['id'] for item in get(f'https://annotations.allmaps.org/images/{imageHash}').json()['items']]

    def imageId(self, annotation):
        return annotation['target']['source']['id'].rstrip('/').split('/')[-1].split(':')[-1]

    def downloadImage(self, annotation, imgFile):
        # the server shrinks a whole-image request to 5000 px on the long side, so the
        # full size (which the annotation's pixel coordinates refer to) is assembled from tiles
        gdal.UseExceptions()
        imageService = annotation['target']['source']['id'].rstrip('/')
        info = get(f'{imageService}/info.json').json()
        width, height = info['width'], info['height']
        size = info['tiles'][0]['width']
        part = imgFile + '.part'
        out = gdal.GetDriverByName('GTiff').Create(part, width, height, 3, gdal.GDT_Byte, ['COMPRESS=LZW'])
        for y in range(0, height, size):
            for x in range(0, width, size):
                w, h = min(size, width - x), min(size, height - y)
                tile = get(f'{imageService}/{x},{y},{w},{h}/{w},/0/default.tif')
                gdal.FileFromMemBuffer('/vsimem/tile.tif', tile.content)
                source = gdal.Open('/vsimem/tile.tif')
                if (source.RasterXSize, source.RasterYSize) != (w, h):
                    raise RuntimeError(f'Tile at {x},{y} came back {source.RasterXSize}x{source.RasterYSize}, expected {w}x{h}')
                for band in (1, 2, 3):
                    pixels = source.GetRasterBand(min(band, source.RasterCount)).ReadRaster()
                    out.GetRasterBand(band).WriteRaster(x, y, w, h, pixels)
                source = None
                gdal.Unlink('/vsimem/tile.tif')
            print(f'   rows {min(y + size, height)}/{height}')
        out = None
        os.replace(part, imgFile)


class LibraryOfCongress(SourceRepository):

    # identifiers are the part of a LOC IIIF image service ID after "service:",
    # e.g. gmd:gmd376m:g3764m:g3764cm:g037111887:03711_1887-0001
    # (https://tile.loc.gov/image-services/iiif/service:<identifier>)

    def imageService(self, identifier):
        return f'https://tile.loc.gov/image-services/iiif/service:{identifier}'

    def annotationURLs(self, identifier):
        # Allmaps names an image by the first 16 characters of the SHA-1 of its IIIF URL
        imageHash = hashlib.sha1(self.imageService(identifier).encode()).hexdigest()[:16]
        return [item['id'] for item in get(f'https://annotations.allmaps.org/images/{imageHash}').json()['items']]

    def serviceId(self, annotation):
        return annotation['target']['source']['id'].rstrip('/').split('service:')[1]

    def imageId(self, annotation):
        return self.serviceId(annotation).replace(':', '-')

    def downloadImage(self, annotation, imgFile):
        # the uncompressed master TIFF
        master = 'https://tile.loc.gov/storage-services/master/' + self.serviceId(annotation).replace(':', '/') + '.tif'
        part = imgFile + '.part'
        with get(master, stream=True) as response, open(part, 'wb') as fd:
            for chunk in response.iter_content(chunk_size=1 << 20):
                fd.write(chunk)
        os.replace(part, imgFile)

    def description(self, identifier):
        # Allmaps copies the item's title into each annotation (`partOf` the canvas, then the manifest),
        # so the downloaded annotations are enough; the date is not in them
        for file in sorted(glob.glob('./tmp/annotations/*.json')):
            with open(file) as f:
                annotation = json.load(f)
            for canvas in annotation['target']['source'].get('partOf', []):
                for manifest in canvas.get('partOf', []):
                    for labels in manifest.get('label', {}).values():
                        if labels:
                            return labels[0].rstrip('.')
        return None


SOURCE_REPOSITORIES = {
    'digitalcommonwealth': DigitalCommonwealth,
    'harvard': Harvard,
    'loc': LibraryOfCongress,
}

#########################################
#####                               #####
#####    STEP 0: set arguments      #####
#####    so script can be run       #####
#####    from the command line      #####
#####                               #####
#########################################

parser = argparse.ArgumentParser(description='Tools to help in the process of geotransforming urban atlases.')
parser.add_argument('--step', metavar='{download-inputs, allmaps-transform, warp-plates, mosaic-plates, create-xyz, write-extents, write-wasabi}', type=str, 
                    help='steps to execute (default: download-inputs)', default='download-inputs', dest='step')
parser.add_argument('-id', '--identifier', type=str,
                    help='item ID in the source repository, e.g. commonwealth:abc123xyz, or drs:3764714 for harvard', dest='identifier')
parser.add_argument('--sourceRepository', type=str, choices=sorted(SOURCE_REPOSITORIES), default='digitalcommonwealth',
                    help='repository the item comes from (default: digitalcommonwealth)', dest='sourceRepository')
args = parser.parse_args()

def proceed(nextFunction, *args, **kwargs):
    choice = input(f"Do you want to proceed to {nextFunction.__name__}? (y/n): ").strip().lower()
    if choice == "y":
        nextFunction(*args, **kwargs)

#########################################
#####                               #####
#####    STEP 1: `downloadInputs`   #####
#####    to retrieve all georef     #####
#####    annotations and images     #####
#####                               #####
#########################################

def downloadInputs(identifier, source):

    if not identifier:
        print("ERROR: `download-inputs` needs an --identifier")
        return

    # get the Allmaps annotation URLs for this item

    annotationURLs = source.annotationURLs(identifier)

    # download each annotation and save as .json file,
    # noting which image each one georeferences

    annotations = {}
    print(f"\nBeginning to download {len(annotationURLs)} annotations...\n")
    for allmapsMapURL in annotationURLs:
        print(f'⤵️ Downloading annotation {allmapsMapURL}')
        mapId = allmapsMapURL[-16:]
        allmapsAnnotation = get(allmapsMapURL).json()
        with open(f'./tmp/annotations/{mapId}.json', 'w') as f:
            json.dump(allmapsAnnotation, f)
        annotations[mapId] = allmapsAnnotation

    print("✅   All annotations downloaded!")

    # download any images not present in directory

    imageIndex = {}
    for mapId, annotation in annotations.items():
        imgID = source.imageId(annotation)
        imageIndex[mapId] = imgID
        imgFile = f'./tmp/img/{imgID}.tif'
        if os.path.isfile(imgFile) == True:
            print(f'⏭️ Skipping {imgFile}, already exists...')
        else:
            print(f'⤵️ Downloading image {annotation["target"]["source"]["id"]}')
            source.downloadImage(annotation, imgFile)

    with open(IMAGE_INDEX, 'w') as f:
        json.dump(imageIndex, f, indent=2)

    print("✅   All images downloaded!")

    # create tileset.json template

    print("Creating template `tileset.json` file...")

    template = get(TEMPLATE_URL).json()
    tileset = open('output/tileset.json', 'w+')
    tileset.write(json.dumps(template, indent=2))
    tileset.close()

    print("✅   Template `tileset.json` file created in `output` directory!\n")

    proceed(allmapsTransform, identifier, source)

#########################################
#####                               #####
#####   STEP 2: `allmapsTransform`  #####
#####   to transform pixel mask     #####
#####       into a .geojson         #####
#####                               #####
#########################################

def allmapsTransform(identifier, source):
    
    # define path variables and lists for error handling

    path = "./tmp/annotations/"
    outPath = path+"transformed/"

    # loop through `path` and 
    # transform each JSON into GeoJSON
    # using Allmaps CLI as subprocess
    
    for f in os.listdir(path):
        mapId = os.path.splitext(f)[0]
        isFile = os.path.isfile(path+f)
        
        if not f.startswith('.') and isFile == True:
            
            d=json.load(open(path+f))
            if ((d['body']['features'])):
                
                print(f'⤵️ Transforming {f} into a geojson...')
                name = os.path.splitext(f)[0]+'-transformed.geojson'
                footprint = open(outPath+name, "w")
                cmd = ["allmaps", "transform", "resource-mask", f]
                subprocess.run(cmd, cwd=path, stdout=footprint)
                plateSchema = {"geometry": "Polygon", "properties": {"imageId": "str"}}
                
                try:
                    gdf = gpd.read_file(outPath+name)
                    request = requests.get(f'https://api.allmaps.org/maps/{mapId}')
                    response = request.json()
                    uri = response['_allmaps']['id'][-16:]
                    gdf.to_file(outPath+name, driver="GeoJSON", schema=plateSchema)
                except:
                    print("Someting went wrong!")

            # save geojson to file
        
    # merge, dissolve, specify precision

    print("✅   All pixel masks transformed!\n")
    print("Generating `plates.geojson` file...\n")


    # merge masks using geopandas

    masks = glob.iglob(outPath+'*.geojson')
    plates = gpd.pd.concat([gpd.read_file(mask) for mask in masks])
    fields = ['identifier', 'name', 'allmapsMapID', 'digitalCollectionsPermalinkPlate']
    plates[fields] = ''
    polySchema = {"geometry": "Polygon", "properties": {"imageId": "str", "identifier": "str", "name": "str", "allmapsMapID": "str", "digitalCollectionsPermalinkPlate": "str"}}
    multipolySchema = {"geometry": "MultiPolygon", "properties": {"imageId": "str", "identifier": "str", "name": "str", "allmapsMapID": "str", "digitalCollectionsPermalinkPlate": "str"}}
    plates.to_file("output/plates.geojson", driver="GeoJSON", schema=polySchema)

    # dissolve plates file and
    # save according to geometry type
    
    try:
        diss = plates.dissolve()
        multiPolyCheck = 'MultiPolygon' in diss['geometry'].geom_type.values
        if multiPolyCheck == True:
            diss.to_file("tmp/plates-dissolved.geojson", driver="GeoJSON", schema=multipolySchema)
        else:
            diss.to_file("tmp/plates-dissolved.geojson", driver="GeoJSON", schema=polySchema)
        if os.path.exists("tmp/errors") == True:
            print("You can delete the `tmp/errors` directory.\n")
        print("✅   All `plates` files have been created!\n")
        print("You can now proceed to the `warp-plates` step.\n")
    except RuntimeError as e:
        print(e)
    
    # trim to 4 decimal pts

    out=open("plates-precise.geojson", "w")
    cmd=["mapshaper", "plates-dissolved.geojson", "-o", "precision=0.0001", "plates-precise.geojson"]
    subprocess.run(cmd, cwd="tmp/", stdout=out)

    # populate tileset with appropriate metadata

    with open('tmp/plates-precise.geojson') as f:
        d = json.load(f)
        coords=d['features'][0]['geometry']['coordinates']

    geom=MultiPolygon([Polygon(ring[0]) for ring in coords]) if len(coords) > 1 else Polygon(coords[0])


    gdf = gpd.GeoDataFrame(
        geometry=[geom],
        crs="EPSG:4326"
    )

    data = get(TEMPLATE_URL).json()
    ark_id = os.path.basename(os.getcwd())

    if identifier:
        description = source.description(identifier)
        if description:
            data['description'] = description
        else:
            print("ℹ️  This source repository can't supply a description; fill in `description` in `output/tileset.json` by hand.")

    data['bounds'] = gdf.total_bounds.tolist()
    data['tiles'] = [f"https://s3.us-east-2.wasabisys.com/urbanatlases/{ark_id}/tiles/{{z}}/{{x}}/{{y}}.png"]
    data['data'] = [f"https://s3.us-east-2.wasabisys.com/urbanatlases/{ark_id}/plates.geojson"]

    with open("output/tileset.json", "w") as f:
        json.dump(data, f, indent=4)
    
    proceed(warpPlates)

#########################################
#####                               #####
#####       STEP 3: `warpPlates`    #####
#####       to turn map images      #####
#####         into GeoTIFFs         #####
#####                               #####
#########################################

def warpPlates():

    # set transformation and path variables

    gdal.UseExceptions()
    transformer = Transformer.from_crs("EPSG:4326", "EPSG:3857", always_xy=True)
    path="./tmp/annotations/"

    # `download-inputs` records which image each annotation warps;
    # directories downloaded before it did fall back to the
    # last 9 characters of the annotation's `partOf` ID

    imageIndex = {}
    if os.path.isfile(IMAGE_INDEX):
        with open(IMAGE_INDEX) as f:
            imageIndex = json.load(f)

    # loop through annotations and
    # perform GDAL warp

    for file in os.listdir(path):
        isFile = os.path.isfile(path+file)
        if not file.startswith('.') and isFile == True:

            print(f'🏔   Registering GCPs from annotation...')
            annotation = json.load(open(path+file))
            mapId = os.path.splitext(file)[0]
            imgID = imageIndex.get(mapId) or annotation['target']['source']['partOf'][0]['id'][-9:]

            # correlate pixel and spatial coordinates
            
            gcps = []
            for gcp in annotation['body']['features']:
                    # print(gcp['properties']['resourceCoords'])
                    xt, yt = transformer.transform(
                        gcp['geometry']['coordinates'][0], gcp['geometry']['coordinates'][1])
                    line = float(gcp['properties']['resourceCoords'][1])
                    pixel = float(gcp['properties']['resourceCoords'][0])
                    g = gdal.GCP(xt, yt, 0, pixel, line)
                    gcps.append(g)
            sourceImg = gdal.Open(f'./tmp/img/{imgID}.tif')
            
            # # nearblack hack

            # for b in [1, 2, 3]:
            # 	band = archivalImage.GetRasterBand(b)
            # 	readableBand = band.ReadAsArray()
            # 	readableBand[np.where(readableBand == 0)] = 1

            # follow the transformation chosen in Allmaps (the same one allmaps-transform uses for the cutline):
            # thin plate spline, or first-order polynomial. Any other choice (Helmert, projective, higher-order
            # polynomial) is not supported here: warn and warp as first-order polynomial, as before.
            transformation = annotation['body'].get('transformation', {})
            transformationType = transformation.get('type')
            if transformationType == 'thinPlateSpline':
                transformationOptions = {'tps': True}
            else:
                if transformationType not in (None, 'polynomial') or transformation.get('options', {}).get('order', 1) != 1:
                    chosen = transformationType if transformationType != 'polynomial' else f'polynomial of order {transformation["options"]["order"]}'
                    print(f'⚠️   {file}: the Allmaps transformation "{chosen}" does not have an exact match in the gdal transformation library. The transformation will be executed as a first-order polynomial, which may not match the Allmaps transformation. Switch this map to polynomial or thin plate spline in Allmaps for a matching result.')
                # name the method: GDAL 3.11+ otherwise fits a homography when there are only 4 or 5 GCPs
                transformationOptions = {'polynomialOrder': 1,
                                         'transformerOptions': ['SRC_METHOD=GCP_POLYNOMIAL']}

            # set variables for GDAL translate and
            # execute

            translateOptions = gdal.TranslateOptions(
                format='GTiff',
                GCPs=gcps,
                outputSRS='EPSG:3857'
            )

            gdal.Translate(
                f'./tmp/img/{mapId}-translated.tif',
                sourceImg,
                options = translateOptions
            )
                        
            # set options for GDAL warp and
            # execute

            cutline = f'./tmp/annotations/transformed/{mapId}-transformed.geojson'
            
            # calc area to dynamically set x/yres
            with open(cutline) as f:
                features = json.load(f)["features"]
            polygon = Polygon(features[0]["geometry"]["coordinates"][0])
            geod = Geod(ellps="WGS84")
            poly_area = geod.geometry_area_perimeter(polygon)[0]

            warpOptions = gdal.WarpOptions(
                                    format='GTiff',
                                    copyMetadata=True,
                                    multithread=True,
                                    dstSRS="EPSG:3857",
                                    creationOptions=['COMPRESS=LZW', 'BIGTIFF=YES'],
                                    **transformationOptions,
                                    resampleAlg='cubic',
                                    dstAlpha=True,
                                    dstNodata=0,
                                    xRes=0.1 if poly_area < 50000000 else 0.3,
                                    yRes=0.1 if poly_area < 50000000 else 0.3,
                                    targetAlignedPixels=True,
                                    cutlineDSName=cutline,
                                    cropToCutline=True,
                                    )
            warpedPlate = f'./tmp/warped/{mapId}-warped.tif'
            isFile = os.path.isfile(warpedPlate)

            if isFile == True:
                print(f'⏭️   Skipping {warpedPlate}, already exists...')
                os.remove(f'./tmp/img/{mapId}-translated.tif')
            else:
                print(f'💫 Creating warped TIFF in EPSG:3857 for {mapId}.json')
                gdal.Warp(f'./tmp/warped/{mapId}-warped.tif',
                            f'./tmp/img/{mapId}-translated.tif', options=warpOptions)

                print(f'🚮   Deleting temporary translate file for {mapId}.json')
                os.remove(f'./tmp/img/{mapId}-translated.tif')
    
    proceed(mosaicPlates)

#########################################
#####                               #####
#####     STEP 4: `mosaicPlates`    #####
#####      to create virtually      #####
#####        mosaiqued raster       #####
#####                               #####
#########################################

def mosaicPlates():

    # define vrt options and orderFile exist variable

    vrtOptions = gdal.BuildVRTOptions(
        resolution = 'highest',
        outputSRS = 'EPSG:3857',
        separate = False,
        srcNodata = 0
        )
    orderFile = os.path.exists("tmp/sort-order.txt")

    if orderFile == True:
        platesForMosaic = open("tmp/sort-order.txt", "r")
        path = "tmp/warped/"
        print('➡️  Beginning to create VRT')
        gdal.BuildVRT('tmp/mosaic.vrt', platesForMosaic, options=vrtOptions)
        print('🎉 Created the VRT. You can now run the final command, `create-xyz`!')

    else:
        platesForMosaic = []
        warpedPlates = {}
        path = "tmp/warped/"

        # sort plates from small to large

        for f in os.listdir(path):
            isFile = os.path.isfile(path+f)
            if not f.startswith('.') and isFile == True and f.endswith('.tif'):
                plate = path+f
                size = os.path.getsize(plate)
                warpedPlates[plate] = size
        sortedPlates = sorted(warpedPlates.items(), key=lambda x:x[1], reverse=True)

        # append sorted files to new list to be mosaiqued

        for f in sortedPlates:
            platesForMosaic.append(f[0])

        print('➡️  Beginning to create VRT')

        gdal.BuildVRT('tmp/mosaic.vrt', platesForMosaic, options=vrtOptions)

        print('🎉 Completed creating the VRT. You can now run the final command, `create-xyz`!')

        proceed(createXYZ)

    return

#########################################
#####                               #####
#####       STEP 5: `createXYZ`     #####
#####         to create final       #####
#####           XYZ tileset         #####
#####                               #####
#########################################

def createXYZ():
    
    path="./"
    cmd = [
        "gdal2tiles.py", "--xyz", "-z", "13-20", "--exclude", "--processes", "4", "tmp/mosaic.vrt", "output/tiles"
    ]

    print("Beginning to generate XYZ tiles...")
    subprocess.run(
        cmd,
        cwd=path
    )

    print('🎉 XYZ tiles have been created. All files are in the `output` directory, ready to be ingested into Atlascope!')

    return

#########################################
#####                               #####
#####    STEP 6: `writeToExtents`   #####
#####     to update extent file     #####
#####       in metadata repo        #####
#####                               #####
#########################################

def writeToExtents(url):

    # we'll load from and write to this path -- be careful!
    # because this is our GitHub repository,
    # changes can be rolled back by discarding from git/GitHub Desktop

    extentsPath="/Users/geoprocessing/Documents/GitHub/lmec-digital-library-metadata/atlascope/atlascope-boston/boston-volume-extents.geojson"

    with open(extentsPath) as f:
        data = json.load(f)

    template=copy.deepcopy(data['features'][0])
    data['features'].insert(0,template)

    # update properties

    with open('output/tileset.json') as f:
        tileset = json.load(f)

    newAtlas=data['features'][0]['properties']

    newAtlas['identifier'] = f"ark:/76611/{tileset['tiles'][0][48:57]}"
    newAtlas['publisherShort'] = tileset['description'][tileset['description'].find("(")+1:-7]
    newAtlas['year'] = tileset['description'][-5:-1]
    newAtlas['bibliographicEntry'] = f"_{tileset['description'].split("(")[0].strip()}_ ({tileset['description'].split("(")[1]}"
    newAtlas['source'] = { "type": "tilejson", "url": f"https://s3.us-east-2.wasabisys.com/urbanatlases/{tileset['tiles'][0][48:57]}/tileset.json"}
    newAtlas['catalogPermalink'] = f"https://collections.leventhalmap.org/search/{url}"
    newAtlas['heldBy'] = [ "" ]
    newAtlas['sponsors'] = [ "" ]

    # update geometry

    with open('tmp/plates-precise.geojson') as f:
        d = json.load(f)
        geom=d['features'][0]['geometry']

    data['features'][0]['geometry'] = geom

    with open(extentsPath, "w") as f:
        json.dump(data, f)

#########################################
#####                               #####
#####    STEP 7: `writeToWasabi`    #####
#####    to copy `output` contents  #####
#####       to Wasabi bucket        #####
#####                               #####
#########################################

def writeToWasabi():

    id=os.getcwd()[os.getcwd().find("atlases/"):].replace("atlases/","").strip()

    os.environ["AWS_MAX_CONCURRENT_REQUESTS"] = "20"
    os.environ["AWS_S3_MAX_CONCURRENT_REQUESTS"] = "20"

    cmd = [
        "aws", "s3", "sync",
        "output/",
        f"s3://urbanatlases/{id}/",
        "--endpoint-url", "https://s3.us-east-2.wasabisys.com",
        "--region", "us-east-2",
    ]

    subprocess.run(cmd, check=True)


#########################################
#####                               #####
#####  `createDirectoryStructure`   #####
#####   is run at every step to     #####
#####    avoid funny business       #####
#####                               #####
#########################################

def createDirectoryStructure():
    d = os.path.exists
    if not d('./tmp'):
        os.mkdir('./tmp')
    if not d('./tmp/img'):
        os.mkdir('./tmp/img')
    if not d('./tmp/annotations'):
        os.mkdir('./tmp/annotations')
    if not d('./tmp/warped'):
        os.mkdir('./tmp/warped')
    if not d('./output'):
        os.mkdir('./output')
    if not d('./tmp/annotations/transformed'):
        os.mkdir('./tmp/annotations/transformed') 

#########################################
#####                               #####
#####     define which functions    #####
#####       are associated with     #####
#####          which step           #####
#####                               #####
#########################################

if __name__ == "__main__":
        
    # no matter what step we're running
    # first run the directory structure function
    # to ensure that the right subdirectories exist

    createDirectoryStructure()
    source = SOURCE_REPOSITORIES[args.sourceRepository]()

    if args.step == 'download-inputs':
        downloadInputs(args.identifier, source)
    elif args.step == 'allmaps-transform':
        allmapsTransform(args.identifier, source)
    elif args.step == 'warp-plates':
        warpPlates()
    elif args.step == 'mosaic-plates':
        mosaicPlates()
    elif args.step =='create-xyz':
        createXYZ()
    elif args.step =='write-extents':
        writeToExtents(args.identifier)
    elif args.step =='write-wasabi':
        writeToWasabi()
    else:
        print("ERROR: Step not recognized")