import json

def merge_bin_data():
    # 1. Parse the text file into a dictionary
    bin_status_map = {}
    with open('Bins Data.txt', 'r') as txt_file:
        for line in txt_file:
            line = line.strip()
            # Look for lines containing the ' - ' separator
            if ' - ' in line:
                # Split only on the first ' - ' to separate bin ID from status
                parts = line.split(' - ', 1)
                bin_id = parts[0].strip()
                status = parts[1].strip()
                bin_status_map[bin_id] = status

    # 2. Load the original JSON file
    with open('full_yard_layout.json', 'r') as json_file:
        yard_data = json.load(json_file)

    # 3. Update the JSON data
    # We iterate through the 'zones' array where the bin objects live
    for item in yard_data.get('zones', []):
        current_bin = item.get('bin')
        
        # If the bin exists in our text file mapping, add the new classification
        if current_bin in bin_status_map:
            item['inventory_status'] = bin_status_map[current_bin]
        else:
            item['inventory_status'] = "Empty"

    # 4. Save the safely merged data to a brand new file
    with open('updated_yard_layout.json', 'w') as output_file:
        json.dump(yard_data, output_file, indent=2)
        
    print("Merge complete! Saved to updated_yard_layout.json")

if __name__ == "__main__":
    merge_bin_data()